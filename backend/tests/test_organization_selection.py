"""Organization discovery and per-request organization selection."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models import Incident, Organization, OrganizationMember, OrganizationSettings, UserProfile
from tests.conftest import auth_headers, make_token


def _user(db: Session, email: str) -> UserProfile:
    user = UserProfile(id=uuid.uuid4(), email=email)
    db.add(user)
    db.flush()
    return user


def _org(db: Session, name: str, *, deleted: bool = False) -> Organization:
    org = Organization(
        name=name,
        slug=f"{name.lower().replace(' ', '-')}-{uuid.uuid4().hex[:8]}",
        deleted_at=datetime.now(tz=timezone.utc) if deleted else None,
    )
    db.add(org)
    db.flush()
    db.add(OrganizationSettings(organization_id=org.id))
    db.flush()
    return org


def _member(
    db: Session,
    org: Organization,
    user: UserProfile,
    *,
    role: str,
    status: str = "active",
    created_at: datetime | None = None,
) -> OrganizationMember:
    membership = OrganizationMember(
        organization_id=org.id,
        user_id=user.id,
        role=role,
        status=status,
    )
    if created_at is not None:
        membership.created_at = created_at
    db.add(membership)
    db.flush()
    return membership


def _incident(db: Session, org: Organization, title: str) -> Incident:
    incident = Incident(organization_id=org.id, title=title, status="open")
    db.add(incident)
    db.flush()
    return incident


def test_unauthenticated_organization_list_is_rejected(client: TestClient):
    resp = client.get("/organizations")
    assert resp.status_code == 401


def test_single_membership_lists_one_organization(
    client: TestClient, session_factory: sessionmaker[Session]
):
    db = session_factory()
    user = _user(db, "solo@example.com")
    org = _org(db, "Solo Org")
    _member(db, org, user, role="owner")
    db.commit()

    resp = client.get("/organizations", headers=auth_headers(make_token(str(user.id), user.email)))
    assert resp.status_code == 200
    body = resp.json()["organizations"]
    assert body == [
        {"id": str(org.id), "name": "Solo Org", "slug": org.slug, "role": "owner"}
    ]


def test_multiple_memberships_return_each_role(
    client: TestClient, session_factory: sessionmaker[Session]
):
    db = session_factory()
    now = datetime.now(tz=timezone.utc)
    user = _user(db, "multi@example.com")
    first = _org(db, "Alpha")
    second = _org(db, "Beta")
    _member(db, first, user, role="owner", created_at=now)
    _member(db, second, user, role="member", created_at=now + timedelta(seconds=1))
    db.commit()

    token = make_token(str(user.id), user.email)
    resp = client.get("/organizations", headers=auth_headers(token))
    assert resp.status_code == 200
    listed = resp.json()["organizations"]
    assert [(item["name"], item["role"]) for item in listed] == [
        ("Alpha", "owner"),
        ("Beta", "member"),
    ]

    stale = client.get(
        "/organizations",
        headers=auth_headers(token, uuid.uuid4()),
    )
    assert stale.status_code == 200
    assert stale.json()["organizations"] == listed

    no_header = client.get("/organizations", headers=auth_headers(token))
    assert no_header.json()["organizations"] == listed


def test_removed_deleted_and_foreign_organizations_are_excluded(
    client: TestClient, session_factory: sessionmaker[Session]
):
    db = session_factory()
    user = _user(db, "filter@example.com")
    other = _user(db, "other@example.com")
    active = _org(db, "Visible")
    removed = _org(db, "Removed")
    deleted = _org(db, "Deleted")
    foreign = _org(db, "Foreign")
    _member(db, active, user, role="viewer")
    _member(db, removed, user, role="admin", status="removed")
    _member(db, deleted, user, role="owner")
    _member(db, foreign, other, role="owner")
    deleted.deleted_at = datetime.now(tz=timezone.utc)
    db.commit()

    resp = client.get(
        "/organizations",
        headers=auth_headers(make_token(str(user.id), user.email)),
    )
    assert resp.status_code == 200
    names = [item["name"] for item in resp.json()["organizations"]]
    assert names == ["Visible"]


def test_existing_user_without_active_memberships_gets_empty_list(
    client: TestClient, session_factory: sessionmaker[Session]
):
    db = session_factory()
    user = _user(db, "empty@example.com")
    db.commit()

    token = make_token(str(user.id), user.email)
    listed = client.get("/organizations", headers=auth_headers(token))
    assert listed.status_code == 200
    assert listed.json() == {"organizations": []}

    profile = client.get("/auth/me", headers=auth_headers(token))
    assert profile.status_code == 403


def test_first_sign_in_still_provisions_a_personal_organization(client: TestClient):
    token = make_token(str(uuid.uuid4()), "newcomer@example.com")
    resp = client.get("/organizations", headers=auth_headers(token))
    assert resp.status_code == 200
    organizations = resp.json()["organizations"]
    assert len(organizations) == 1
    assert organizations[0]["role"] == "owner"
    assert organizations[0]["name"] == "newcomer's Organization"


def test_authorized_selection_switches_role_and_resources(
    client: TestClient, session_factory: sessionmaker[Session]
):
    db = session_factory()
    now = datetime.now(tz=timezone.utc)
    user = _user(db, "switch@example.com")
    org_a = _org(db, "Organization A")
    org_b = _org(db, "Organization B")
    _member(db, org_a, user, role="owner", created_at=now)
    _member(db, org_b, user, role="member", created_at=now + timedelta(seconds=1))
    incident_a = _incident(db, org_a, "incident in A")
    incident_b = _incident(db, org_b, "incident in B")
    db.commit()

    token = make_token(str(user.id), user.email)
    headers_a = auth_headers(token, org_a.id)
    headers_b = auth_headers(token, org_b.id)

    me_a = client.get("/auth/me", headers=headers_a)
    me_b = client.get("/auth/me", headers=headers_b)
    assert me_a.status_code == 200
    assert me_b.status_code == 200
    assert me_a.json()["organization"]["id"] == str(org_a.id)
    assert me_a.json()["role"] == "owner"
    assert me_b.json()["organization"]["id"] == str(org_b.id)
    assert me_b.json()["role"] == "member"

    listed_a = client.get("/incidents", headers=headers_a)
    listed_b = client.get("/incidents", headers=headers_b)
    assert [item["id"] for item in listed_a.json()] == [str(incident_a.id)]
    assert [item["id"] for item in listed_b.json()] == [str(incident_b.id)]

    cross = client.get(f"/incidents/{incident_b.id}", headers=headers_a)
    assert cross.status_code == 404


def test_invalid_and_unauthorized_selection_does_not_fall_back(
    client: TestClient, session_factory: sessionmaker[Session]
):
    db = session_factory()
    now = datetime.now(tz=timezone.utc)
    user = _user(db, "selector@example.com")
    home = _org(db, "Home")
    deleted = _org(db, "Gone")
    removed_org = _org(db, "Former")
    foreign = _org(db, "Not Mine")
    # Give memberships distinct timestamps so the default organization is
    # determined by creation time, not by an organization-id tie-break.
    _member(db, home, user, role="owner", created_at=now)
    _member(db, deleted, user, role="member", created_at=now + timedelta(seconds=1))
    removed = _member(
        db, removed_org, user, role="member", created_at=now + timedelta(seconds=2)
    )
    deleted.deleted_at = datetime.now(tz=timezone.utc)
    db.commit()

    token = make_token(str(user.id), user.email)
    default = client.get("/auth/me", headers=auth_headers(token))
    assert default.status_code == 200
    assert default.json()["organization"]["id"] == str(home.id)
    assert default.json()["role"] == "owner"

    invalid = client.get(
        "/auth/me",
        headers={**auth_headers(token), "X-Organization-Id": "not-a-uuid"},
    )
    assert invalid.status_code == 400

    unauthorized = client.get("/auth/me", headers=auth_headers(token, foreign.id))
    assert unauthorized.status_code == 403

    gone = client.get("/auth/me", headers=auth_headers(token, deleted.id))
    assert gone.status_code == 403

    removed.status = "removed"
    db.commit()
    former = client.get("/auth/me", headers=auth_headers(token, removed_org.id))
    assert former.status_code == 403


def test_owner_privileges_do_not_transfer_to_member_organization(
    client: TestClient, session_factory: sessionmaker[Session]
):
    db = session_factory()
    user = _user(db, "roles@example.com")
    org_a = _org(db, "Owned")
    org_b = _org(db, "Joined")
    _member(db, org_a, user, role="owner")
    _member(db, org_b, user, role="member")
    db.commit()

    token = make_token(str(user.id), user.email)
    allowed = client.post(
        "/organizations/invitations",
        headers=auth_headers(token, org_a.id),
        json={"email": "hire@example.com", "role": "member"},
    )
    denied = client.post(
        "/organizations/invitations",
        headers=auth_headers(token, org_b.id),
        json={"email": "hire@example.com", "role": "member"},
    )
    assert allowed.status_code == 201
    assert denied.status_code == 403


def test_identical_membership_timestamps_use_organization_id_order(
    client: TestClient, session_factory: sessionmaker[Session]
):
    db = session_factory()
    same_time = datetime.now(tz=timezone.utc)
    user = _user(db, "tie@example.com")
    first = _org(db, "Tie A")
    second = _org(db, "Tie B")
    _member(db, first, user, role="owner", created_at=same_time)
    _member(db, second, user, role="member", created_at=same_time)
    db.commit()

    expected_id = str(min(first.id, second.id))
    token = make_token(str(user.id), user.email)
    listed = client.get("/organizations", headers=auth_headers(token))
    profile = client.get("/auth/me", headers=auth_headers(token))

    assert listed.status_code == 200
    assert profile.status_code == 200
    assert listed.json()["organizations"][0]["id"] == expected_id
    assert profile.json()["organization"]["id"] == expected_id
    assert listed.json()["organizations"][0]["id"] == profile.json()["organization"]["id"]


def test_empty_or_malformed_organization_header_does_not_fall_back(
    client: TestClient, session_factory: sessionmaker[Session]
):
    db = session_factory()
    user = _user(db, "header@example.com")
    org = _org(db, "Header Home")
    _member(db, org, user, role="owner")
    db.commit()

    token = make_token(str(user.id), user.email)
    default = client.get("/incidents", headers=auth_headers(token))
    assert default.status_code == 200

    empty = client.get(
        "/incidents",
        headers={**auth_headers(token), "X-Organization-Id": ""},
    )
    malformed = client.get(
        "/incidents",
        headers={**auth_headers(token), "X-Organization-Id": "not-a-uuid"},
    )
    whitespace = client.get(
        "/incidents",
        headers={**auth_headers(token), "X-Organization-Id": "   "},
    )
    assert empty.status_code == 400
    assert malformed.status_code == 400
    assert whitespace.status_code == 400


def test_missing_header_uses_earliest_active_membership(
    client: TestClient, session_factory: sessionmaker[Session]
):
    db = session_factory()
    now = datetime.now(tz=timezone.utc)
    user = _user(db, "default@example.com")
    later = _org(db, "Later")
    earlier = _org(db, "Earlier")
    _member(db, later, user, role="member", created_at=now + timedelta(minutes=5))
    _member(db, earlier, user, role="admin", created_at=now)
    db.commit()

    resp = client.get("/auth/me", headers=auth_headers(make_token(str(user.id), user.email)))
    assert resp.status_code == 200
    assert resp.json()["organization"]["id"] == str(earlier.id)
    assert resp.json()["role"] == "admin"
