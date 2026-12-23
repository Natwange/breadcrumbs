"""Stage A security characterization tests.

These tests use synthetic organizations and users only. They assert the
isolation rules required for organization boundaries. A failure means the
current implementation does not yet enforce that rule.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.models import (
    Alert,
    EmbeddingRecord,
    Incident,
    InvestigationRun,
    KnowledgeGraphProposal,
    Organization,
    OrganizationMember,
    OrganizationSettings,
    ServiceNode,
    UserProfile,
)
from app.services.integrations.github_client import GithubClient
from app.services.integrations.github_collector import GithubCollector
from app.services.investigation_engine.collector_registry import CollectorRegistry
from app.services.investigation_engine.context_resolver import InvestigationContextResolver
from app.services.investigation_engine.knowledge_context_builder import (
    KnowledgeContextBuilder,
)
from app.services.vector_search.embedding_service import EmbeddingService
from app.services.vector_search.similarity_service import SimilarityService
from tests.conftest import auth_headers, make_token

WEBHOOK_SECRET = "security-audit-webhook-secret"


def _user(db: Session, email: str) -> UserProfile:
    user = UserProfile(id=uuid.uuid4(), email=email)
    db.add(user)
    db.flush()
    return user


def _org(db: Session, name: str) -> Organization:
    org = Organization(name=name, slug=f"{name.lower().replace(' ', '-')}-{uuid.uuid4().hex[:8]}")
    db.add(org)
    db.flush()
    db.add(OrganizationSettings(organization_id=org.id))
    db.flush()
    return org


def _member(
    db: Session, org: Organization, user: UserProfile, *, role: str = "member"
) -> OrganizationMember:
    membership = OrganizationMember(
        organization_id=org.id,
        user_id=user.id,
        role=role,
        status="active",
    )
    db.add(membership)
    db.flush()
    return membership


def _incident(db: Session, org: Organization, title: str) -> Incident:
    incident = Incident(organization_id=org.id, title=title, status="open")
    db.add(incident)
    db.flush()
    return incident


@pytest.fixture()
def tenants(session_factory: sessionmaker[Session]) -> dict:
    """Organization A is the FocusFlow test org. Organization B is separate.

    User 1 and User 2 belong only to A. User 3 belongs to A and B.
    User 4 belongs only to B. User 5 belongs to neither.
    """
    db = session_factory()
    org_a = _org(db, "FocusFlow Test")
    org_b = _org(db, "Separate Test")
    user1 = _user(db, "user1-a@example.com")
    user2 = _user(db, "user2-a@example.com")
    user3 = _user(db, "user3-ab@example.com")
    user4 = _user(db, "user4-b@example.com")
    user5 = _user(db, "user5-none@example.com")
    memberships = {
        "user1": _member(db, org_a, user1, role="owner"),
        "user2": _member(db, org_a, user2, role="member"),
        "user3_a": _member(db, org_a, user3, role="member"),
        "user3_b": _member(db, org_b, user3, role="member"),
        "user4": _member(db, org_b, user4, role="owner"),
    }
    incident_a = _incident(db, org_a, "FocusFlow checkout failure")
    incident_b = _incident(db, org_b, "Separate org outage")
    run_a = InvestigationRun(
        organization_id=org_a.id,
        incident_id=incident_a.id,
        status="completed",
        trigger="audit",
    )
    db.add(run_a)
    proposal_a = KnowledgeGraphProposal(
        organization_id=org_a.id,
        proposal_type="architecture_extraction",
        status="pending",
        payload={"services": [], "dependencies": [], "runbooks": []},
        proposed_by=user1.id,
    )
    db.add(proposal_a)
    node_a = ServiceNode(
        organization_id=org_a.id,
        name="focusflow-server",
        metadata_={"github_repo": "focusflow/server"},
    )
    node_b = ServiceNode(
        organization_id=org_b.id,
        name="other-server",
        metadata_={"github_repo": "other/server"},
    )
    db.add_all([node_a, node_b])
    db.commit()
    return {
        "db": db,
        "org_a": org_a,
        "org_b": org_b,
        "user1": user1,
        "user2": user2,
        "user3": user3,
        "user4": user4,
        "user5": user5,
        "memberships": memberships,
        "incident_a": incident_a,
        "incident_b": incident_b,
        "run_a": run_a,
        "proposal_a": proposal_a,
        "node_a": node_a,
        "node_b": node_b,
    }


def _token(user: UserProfile) -> str:
    return make_token(str(user.id), user.email)


def test_independent_registration_creates_separate_organizations(client: TestClient):
    token_a = make_token(str(uuid.uuid4()), "fresh-a@example.com")
    token_b = make_token(str(uuid.uuid4()), "fresh-b@example.com")

    me_a = client.get("/auth/me", headers=auth_headers(token_a))
    me_b = client.get("/auth/me", headers=auth_headers(token_b))

    assert me_a.status_code == 200
    assert me_b.status_code == 200
    assert me_a.json()["organization"]["id"] != me_b.json()["organization"]["id"]
    assert me_a.json()["organization"]["name"] != "FocusFlow Test"


def test_authorized_users_can_read_their_organization_incident(
    client: TestClient, tenants: dict
):
    for user in (tenants["user1"], tenants["user2"]):
        resp = client.get(
            f"/incidents/{tenants['incident_a'].id}",
            headers=auth_headers(_token(user), tenants["org_a"].id),
        )
        assert resp.status_code == 200
        assert resp.json()["id"] == str(tenants["incident_a"].id)


def test_user_cannot_read_another_organizations_incident_by_id(
    client: TestClient, tenants: dict
):
    resp = client.get(
        f"/incidents/{tenants['incident_a'].id}",
        headers=auth_headers(_token(tenants["user4"]), tenants["org_b"].id),
    )
    assert resp.status_code == 404

    listed = client.get(
        "/incidents",
        headers=auth_headers(_token(tenants["user4"]), tenants["org_b"].id),
    )
    assert listed.status_code == 200
    assert all(item["id"] != str(tenants["incident_a"].id) for item in listed.json())


def test_user_cannot_select_an_organization_they_do_not_belong_to(
    client: TestClient, tenants: dict
):
    resp = client.get(
        "/incidents",
        headers=auth_headers(_token(tenants["user4"]), tenants["org_a"].id),
    )
    assert resp.status_code == 403


def test_user_without_membership_cannot_access_protected_data(
    client: TestClient, tenants: dict
):
    resp = client.get("/incidents", headers=auth_headers(_token(tenants["user5"])))
    assert resp.status_code == 403

    me = client.get("/auth/me", headers=auth_headers(_token(tenants["user5"])))
    assert me.status_code == 403


def test_multi_org_user_can_select_either_authorized_organization(
    client: TestClient, tenants: dict
):
    in_a = client.get(
        f"/incidents/{tenants['incident_a'].id}",
        headers=auth_headers(_token(tenants["user3"]), tenants["org_a"].id),
    )
    in_b = client.get(
        f"/incidents/{tenants['incident_b'].id}",
        headers=auth_headers(_token(tenants["user3"]), tenants["org_b"].id),
    )
    cross = client.get(
        f"/incidents/{tenants['incident_a'].id}",
        headers=auth_headers(_token(tenants["user3"]), tenants["org_b"].id),
    )
    assert in_a.status_code == 200
    assert in_b.status_code == 200
    assert cross.status_code == 404


def test_user_cannot_grant_themselves_membership_in_another_organization(
    client: TestClient, tenants: dict
):
    headers = auth_headers(_token(tenants["user4"]), tenants["org_a"].id)
    invite = client.post(
        "/organizations/invitations",
        headers=headers,
        json={"email": tenants["user4"].email, "role": "owner"},
    )
    assert invite.status_code == 403

    members = client.get("/organizations/members", headers=headers)
    assert members.status_code == 403

    own_org_invite = client.post(
        "/organizations/invitations",
        headers=auth_headers(_token(tenants["user4"]), tenants["org_b"].id),
        json={"email": tenants["user4"].email, "role": "owner"},
    )
    # Creating an invitation is not itself membership. There is no accept API.
    db = tenants["db"]
    memberships = list(
        db.scalars(
            select(OrganizationMember).where(
                OrganizationMember.user_id == tenants["user4"].id,
                OrganizationMember.status == "active",
            )
        ).all()
    )
    assert {row.organization_id for row in memberships} == {tenants["org_b"].id}
    assert own_org_invite.status_code in {201, 403}


def test_cross_organization_writes_are_rejected(client: TestClient, tenants: dict):
    headers = auth_headers(_token(tenants["user4"]), tenants["org_b"].id)
    resolve = client.post(
        f"/incidents/{tenants['incident_a'].id}/resolve",
        headers=headers,
    )
    investigate = client.post(
        f"/api/incidents/{tenants['incident_a'].id}/investigation-runs",
        headers=headers,
    )
    approve = client.post(
        f"/api/knowledge/proposals/{tenants['proposal_a'].id}/approve",
        headers=headers,
    )
    postmortem = client.post(
        f"/api/incidents/{tenants['incident_a'].id}/postmortem",
        headers=headers,
        json={},
    )
    assert resolve.status_code == 404
    assert investigate.status_code == 404
    assert approve.status_code == 404
    assert postmortem.status_code == 404

    db = tenants["db"]
    db.refresh(tenants["incident_a"])
    assert tenants["incident_a"].status == "open"


def test_nested_investigation_resources_are_organization_scoped(
    client: TestClient, tenants: dict
):
    headers_b = auth_headers(_token(tenants["user4"]), tenants["org_b"].id)
    run = client.get(
        f"/api/investigation-runs/{tenants['run_a'].id}",
        headers=headers_b,
    )
    workspace = client.get(
        f"/api/incidents/{tenants['incident_a'].id}/workspace",
        headers=headers_b,
    )
    legacy_run = client.get(
        f"/investigation-runs/{tenants['run_a'].id}",
        headers=headers_b,
    )
    assert run.status_code == 404
    assert workspace.status_code == 404
    assert legacy_run.status_code == 404


def test_cross_organization_knowledge_graph_access_is_rejected(
    client: TestClient, tenants: dict
):
    graph = client.get(
        "/api/knowledge/graph",
        headers=auth_headers(_token(tenants["user4"]), tenants["org_b"].id),
    )
    assert graph.status_code == 200
    names = {service["name"] for service in graph.json()["services"]}
    assert "other-server" in names
    assert "focusflow-server" not in names

    artifact = client.post(
        "/knowledge",
        headers=auth_headers(_token(tenants["user4"]), tenants["org_b"].id),
        json={
            "title": "Org B notes",
            "artifact_type": "architecture_notes",
            "content": "belongs to B",
            "organization_id": str(tenants["org_a"].id),
        },
    )
    assert artifact.status_code == 201
    assert artifact.json()["organization_id"] == str(tenants["org_b"].id)


def test_cross_organization_similarity_search_does_not_leak(tenants: dict):
    db = tenants["db"]
    embedder = EmbeddingService()
    text_a = "FocusFlow checkout TypeError allowed is undefined"
    text_b = "Separate org disk pressure on worker"
    db.add_all(
        [
            EmbeddingRecord(
                organization_id=tenants["org_a"].id,
                source_type="incident",
                source_id=tenants["incident_a"].id,
                embedding_model="local-hash",
                embedding_version="v1",
                embedding=embedder.embed(text_a),
                text_snapshot=text_a,
                metadata_={"title": tenants["incident_a"].title},
            ),
            EmbeddingRecord(
                organization_id=tenants["org_b"].id,
                source_type="incident",
                source_id=tenants["incident_b"].id,
                embedding_model="local-hash",
                embedding_version="v1",
                embedding=embedder.embed(text_b),
                text_snapshot=text_b,
                metadata_={"title": tenants["incident_b"].title},
            ),
        ]
    )
    db.commit()

    current = Incident(
        organization_id=tenants["org_b"].id,
        title=text_a,
        description=text_a,
        status="open",
    )
    db.add(current)
    db.commit()

    context = SimilarityService().find_for_incident(db, tenants["org_b"].id, current)
    leaked = [
        match
        for match in context.similar_incidents
        if match.object_id == tenants["incident_a"].id
    ]
    assert leaked == []


def test_revoked_membership_prevents_subsequent_access(
    client: TestClient, tenants: dict
):
    db = tenants["db"]
    membership = tenants["memberships"]["user2"]
    membership.status = "removed"
    db.commit()

    resp = client.get(
        f"/incidents/{tenants['incident_a'].id}",
        headers=auth_headers(_token(tenants["user2"]), tenants["org_a"].id),
    )
    assert resp.status_code == 403

    fallback = client.get("/incidents", headers=auth_headers(_token(tenants["user2"])))
    assert fallback.status_code == 403


def test_webhook_cannot_be_routed_by_payload_organization(
    client: TestClient,
    tenants: dict,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("BREADCRUMBS_SENTRY_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("BREADCRUMBS_SENTRY_WEBHOOK_ORG_ID", str(tenants["org_a"].id))

    resp = client.post(
        f"/api/webhooks/sentry?secret={WEBHOOK_SECRET}&auto_investigate=false",
        json={
            "organization_id": str(tenants["org_b"].id),
            "data": {
                "organization_id": str(tenants["org_b"].id),
                "event": {"title": "payload org override attempt"},
                "issue": {"id": "sec-1", "title": "payload org override attempt"},
            },
        },
    )
    assert resp.status_code == 201
    db = tenants["db"]
    alert = db.get(Alert, uuid.UUID(resp.json()["alert_id"]))
    incident = db.get(Incident, uuid.UUID(resp.json()["incident_id"]))
    assert alert is not None and incident is not None
    assert alert.organization_id == tenants["org_a"].id
    assert incident.organization_id == tenants["org_a"].id


def test_webhook_rejects_missing_and_invalid_authentication(
    client: TestClient,
    tenants: dict,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("BREADCRUMBS_SENTRY_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("BREADCRUMBS_SENTRY_WEBHOOK_ORG_ID", str(tenants["org_a"].id))
    body = {"data": {"event": {"title": "unauthenticated"}}}

    missing = client.post("/api/webhooks/sentry?auto_investigate=false", json=body)
    invalid = client.post(
        "/api/webhooks/sentry?secret=wrong-secret&auto_investigate=false",
        json=body,
    )
    assert missing.status_code == 401
    assert invalid.status_code == 401


def test_replayed_webhook_does_not_create_duplicate_alerts(
    client: TestClient,
    tenants: dict,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("BREADCRUMBS_SENTRY_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("BREADCRUMBS_SENTRY_WEBHOOK_ORG_ID", str(tenants["org_a"].id))
    payload = {
        "data": {
            "event": {
                "title": "replayed event",
                "event_id": "evt-replay-1",
            },
            "issue": {"id": "issue-replay-1", "title": "replayed event"},
        }
    }
    first = client.post(
        f"/api/webhooks/sentry?secret={WEBHOOK_SECRET}&auto_investigate=false",
        json=payload,
    )
    second = client.post(
        f"/api/webhooks/sentry?secret={WEBHOOK_SECRET}&auto_investigate=false",
        json=payload,
    )
    assert first.status_code == 201
    assert second.status_code in {200, 201, 409}

    db = tenants["db"]
    alerts = list(
        db.scalars(
            select(Alert).where(
                Alert.organization_id == tenants["org_a"].id,
                Alert.title == "replayed event",
            )
        ).all()
    )
    assert len(alerts) == 1


def test_alert_repository_hint_cannot_authorize_a_foreign_repository(tenants: dict):
    db = tenants["db"]
    incident = tenants["incident_b"]
    alert = Alert(
        organization_id=tenants["org_b"].id,
        incident_id=incident.id,
        source="sentry",
        title="hinted repo",
        raw_payload={
            "service": "other-server",
            "github_repo": "focusflow/server",
        },
        fired_at=datetime.now(tz=timezone.utc),
    )
    db.add(alert)
    db.commit()

    resolution = InvestigationContextResolver().resolve(
        db,
        tenants["org_b"].id,
        incident,
        [alert],
        investigation_started_at=datetime.now(tz=timezone.utc),
    )
    repository = resolution["repository"]
    assert repository["status"] != "resolved" or repository["value"] != "focusflow/server"


def test_approved_mapping_alone_does_not_authorize_unowned_repository(tenants: dict):
    """A mapping is an internal pointer, not proof the organization owns the repo."""
    db = tenants["db"]
    node = db.get(ServiceNode, tenants["node_b"].id)
    assert node is not None
    node.metadata_ = {
        "aliases": ["other-server"],
        "github_repo": "focusflow/server",
        "hosting_provider": "render",
        "provider_service_id": "srv-focusflow-not-owned-by-b",
        "provider_service_name": "focusflow-server",
    }
    incident = tenants["incident_b"]
    alert = Alert(
        organization_id=tenants["org_b"].id,
        incident_id=incident.id,
        source="sentry",
        title="mapped foreign resources",
        raw_payload={"service": "other-server"},
        fired_at=datetime.now(tz=timezone.utc),
    )
    db.add(alert)
    db.commit()

    resolution = InvestigationContextResolver().resolve(
        db,
        tenants["org_b"].id,
        incident,
        [alert],
        investigation_started_at=datetime.now(tz=timezone.utc),
    )
    assert resolution["repository"]["status"] != "resolved"
    assert resolution["provider_service"]["status"] != "resolved"


def test_github_collector_does_not_query_an_unauthorized_mapped_repository():
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return httpx.Response(200, json=[])

    client = GithubClient(
        settings=Settings(
            github_token="ghp_security_audit_token",
            github_api_base="https://api.github.com",
        ),
        transport=httpx.MockTransport(handler),
    )
    collector = GithubCollector(client, default_repo="")
    evidence = collector.collect(
        "other-server",
        datetime.now(tz=timezone.utc),
        datetime.now(tz=timezone.utc),
        {
            "github_repo": "focusflow/server",
            "github_repo_authorized": False,
            "repository_status": "unresolved",
        },
    )
    assert evidence == []
    assert requested == []


def test_investigation_context_does_not_authorize_an_unowned_mapped_repository(
    tenants: dict,
):
    db = tenants["db"]
    node = db.get(ServiceNode, tenants["node_b"].id)
    assert node is not None
    node.metadata_ = {"github_repo": "focusflow/server", "aliases": ["other-server"]}
    incident = tenants["incident_b"]
    alert = Alert(
        organization_id=tenants["org_b"].id,
        incident_id=incident.id,
        source="sentry",
        title="collect foreign repo",
        raw_payload={"service": "other-server"},
        fired_at=datetime.now(tz=timezone.utc),
    )
    db.add(alert)
    db.commit()

    context = KnowledgeContextBuilder().build(
        db,
        tenants["org_b"].id,
        incident,
        [alert],
        investigation_started_at=datetime.now(tz=timezone.utc),
    )
    alert_context = CollectorRegistry(
        settings=Settings(github_token="", render_api_key="")
    ).build_alert_context(context, [alert])

    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(200, json=[])

    github = GithubClient(
        settings=Settings(
            github_token="ghp_security_audit_token",
            github_api_base="https://api.github.com",
        ),
        transport=httpx.MockTransport(handler),
    )
    evidence = GithubCollector(github, default_repo="").collect(
        context.affected_service or "other-server",
        datetime.now(tz=timezone.utc),
        datetime.now(tz=timezone.utc),
        alert_context,
    )
    assert alert_context.get("github_repo_authorized") is not True
    assert evidence == []
    assert requested == []
