"""Secure organization invitation and membership authorization tests."""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    AuditLog,
    Base,
    Organization,
    OrganizationInvitation,
    OrganizationMember,
    OrganizationSettings,
    UserProfile,
)
from app.services.organizations import (
    OrganizationError,
    accept_invitation,
    create_invitation,
    hash_invitation_token,
)
from tests.conftest import auth_headers, make_token


def _user(db: Session, email: str) -> UserProfile:
    user = UserProfile(id=uuid.uuid4(), email=email)
    db.add(user)
    db.flush()
    return user


def _org(db: Session, name: str) -> Organization:
    org = Organization(name=name, slug=f"{name.lower()}-{uuid.uuid4().hex[:8]}")
    db.add(org)
    db.flush()
    db.add(OrganizationSettings(organization_id=org.id))
    db.flush()
    return org


def _member(
    db: Session, org: Organization, user: UserProfile, *, role: str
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


def _headers(user: UserProfile, org: Organization | None = None) -> dict[str, str]:
    token = make_token(str(user.id), user.email)
    return auth_headers(token, org.id if org is not None else None)


@pytest.fixture()
def world(session_factory: sessionmaker[Session]) -> dict:
    db = session_factory()
    org_a = _org(db, "alpha")
    org_b = _org(db, "beta")
    owner = _user(db, "owner-a@example.com")
    admin = _user(db, "admin-a@example.com")
    member = _user(db, "member-a@example.com")
    invitee = _user(db, "invitee@example.com")
    other = _user(db, "other@example.com")
    owner_b = _user(db, "owner-b@example.com")
    memberships = {
        "owner": _member(db, org_a, owner, role="owner"),
        "admin": _member(db, org_a, admin, role="admin"),
        "member": _member(db, org_a, member, role="member"),
        "invitee_home": _member(db, org_b, invitee, role="owner"),
        "owner_b": _member(db, org_b, owner_b, role="owner"),
    }
    db.commit()
    return {
        "db": db,
        "org_a": org_a,
        "org_b": org_b,
        "owner": owner,
        "admin": admin,
        "member": member,
        "invitee": invitee,
        "other": other,
        "owner_b": owner_b,
        "memberships": memberships,
    }


def _create_invite(
    client: TestClient,
    actor: UserProfile,
    org: Organization,
    *,
    email: str = "invitee@example.com",
    role: str = "member",
) -> dict:
    resp = client.post(
        "/organizations/invitations",
        headers=_headers(actor, org),
        json={"email": email, "role": role},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_owner_creates_invitation(client: TestClient, world: dict):
    body = _create_invite(client, world["owner"], world["org_a"])
    assert body["email"] == "invitee@example.com"
    assert body["role"] == "member"
    assert body["status"] == "pending"
    assert body["token"]
    assert "token_hash" not in body


def test_admin_creates_permitted_invitation(client: TestClient, world: dict):
    body = _create_invite(client, world["admin"], world["org_a"], role="viewer")
    assert body["role"] == "viewer"
    assert body["status"] == "pending"


def test_invitee_accepts_and_keeps_existing_membership(client: TestClient, world: dict):
    created = _create_invite(client, world["owner"], world["org_a"])
    accept = client.post(
        "/organizations/invitations/accept",
        headers=_headers(world["invitee"]),
        json={
            "token": created["token"],
            "organization_id": str(world["org_b"].id),
            "email": "attacker@example.com",
            "role": "owner",
        },
    )
    assert accept.status_code == 200, accept.text
    assert accept.json()["organization_id"] == str(world["org_a"].id)
    assert accept.json()["role"] == "member"

    listed = client.get(
        "/incidents",
        headers=_headers(world["invitee"], world["org_a"]),
    )
    assert listed.status_code == 200

    home = client.get(
        "/organizations/members",
        headers=_headers(world["invitee"], world["org_b"]),
    )
    assert home.status_code == 200


def test_authorized_user_revokes_pending_invitation(client: TestClient, world: dict):
    created = _create_invite(client, world["owner"], world["org_a"])
    revoked = client.post(
        f"/organizations/invitations/{created['id']}/revoke",
        headers=_headers(world["owner"], world["org_a"]),
    )
    assert revoked.status_code == 200
    assert revoked.json()["status"] == "revoked"
    assert "token" not in revoked.json()
    assert "token_hash" not in revoked.json()

    accept = client.post(
        "/organizations/invitations/accept",
        headers=_headers(world["invitee"]),
        json={"token": created["token"]},
    )
    assert accept.status_code == 400


def test_member_cannot_invite(client: TestClient, world: dict):
    resp = client.post(
        "/organizations/invitations",
        headers=_headers(world["member"], world["org_a"]),
        json={"email": "invitee@example.com", "role": "member"},
    )
    assert resp.status_code == 403


def test_cannot_accept_invitation_for_another_email(client: TestClient, world: dict):
    created = _create_invite(client, world["owner"], world["org_a"])
    resp = client.post(
        "/organizations/invitations/accept",
        headers=_headers(world["other"]),
        json={"token": created["token"]},
    )
    assert resp.status_code == 403


def test_cannot_accept_with_unverified_email(client: TestClient, world: dict):
    created = _create_invite(client, world["owner"], world["org_a"])
    token = make_token(str(world["invitee"].id), world["invitee"].email, email_confirmed=False)
    resp = client.post(
        "/organizations/invitations/accept",
        headers=auth_headers(token),
        json={"token": created["token"]},
    )
    assert resp.status_code == 403
    assert created["token"] not in resp.text


def test_user_metadata_cannot_confirm_email(client: TestClient, world: dict):
    created = _create_invite(client, world["owner"], world["org_a"])
    token = make_token(
        str(world["invitee"].id),
        world["invitee"].email,
        email_confirmed=False,
        user_metadata={"email_verified": True, "email_confirmed_at": "2026-01-01T00:00:00Z"},
    )
    resp = client.post(
        "/organizations/invitations/accept",
        headers=auth_headers(token),
        json={"token": created["token"]},
    )
    assert resp.status_code == 403
    db = world["db"]
    membership = db.scalar(
        select(OrganizationMember).where(
            OrganizationMember.organization_id == world["org_a"].id,
            OrganizationMember.user_id == world["invitee"].id,
        )
    )
    assert membership is None


def test_unavailable_auth_lookup_fails_closed(client: TestClient, world: dict):
    created = _create_invite(client, world["owner"], world["org_a"])
    token = make_token(
        str(world["invitee"].id),
        world["invitee"].email,
        lookup_unavailable=True,
        user_metadata={"email_verified": True},
    )
    resp = client.post(
        "/organizations/invitations/accept",
        headers=auth_headers(token),
        json={"token": created["token"]},
    )
    assert resp.status_code == 403
    assert "could not be established" in resp.json()["detail"]


def test_invitation_expires_in_48_hours(client: TestClient, world: dict):
    body = _create_invite(client, world["owner"], world["org_a"])
    created = datetime.fromisoformat(body["created_at"])
    expires = datetime.fromisoformat(body["expires_at"])
    delta = expires - created
    assert timedelta(hours=47, minutes=59) <= delta <= timedelta(hours=48, minutes=1)


def test_invitation_token_is_absent_from_logs_and_audit(
    client: TestClient, world: dict, caplog: pytest.LogCaptureFixture
):
    with caplog.at_level("DEBUG"):
        created = _create_invite(client, world["owner"], world["org_a"])
        accepted = client.post(
            "/organizations/invitations/accept",
            headers=_headers(world["invitee"]),
            json={"token": created["token"]},
        )
        rejected = client.post(
            "/organizations/invitations/accept",
            headers=_headers(world["other"]),
            json={"token": created["token"], "organization_id": "not-a-uuid"},
        )
    assert accepted.status_code == 200
    assert created["token"] not in accepted.text
    assert created["token"] not in rejected.text
    assert created["token"] not in caplog.text
    db = world["db"]
    audits = list(db.scalars(select(AuditLog)).all())
    for entry in audits:
        rendered = str(entry.metadata_)
        assert created["token"] not in rendered


def test_cannot_accept_expired_invitation(client: TestClient, world: dict):
    created = _create_invite(client, world["owner"], world["org_a"])
    db = world["db"]
    invitation = db.get(OrganizationInvitation, uuid.UUID(created["id"]))
    assert invitation is not None
    invitation.expires_at = datetime.now(tz=timezone.utc) - timedelta(minutes=1)
    db.commit()

    resp = client.post(
        "/organizations/invitations/accept",
        headers=_headers(world["invitee"]),
        json={"token": created["token"]},
    )
    assert resp.status_code == 400


def test_cannot_reuse_accepted_invitation(client: TestClient, world: dict):
    created = _create_invite(client, world["owner"], world["org_a"])
    first = client.post(
        "/organizations/invitations/accept",
        headers=_headers(world["invitee"]),
        json={"token": created["token"]},
    )
    assert first.status_code == 200
    second = client.post(
        "/organizations/invitations/accept",
        headers=_headers(world["invitee"]),
        json={"token": created["token"]},
    )
    assert second.status_code == 400


def test_cannot_manage_another_organizations_invitations(client: TestClient, world: dict):
    created = _create_invite(client, world["owner"], world["org_a"])
    listed = client.get(
        "/organizations/invitations",
        headers=_headers(world["owner_b"], world["org_b"]),
    )
    assert listed.status_code == 200
    assert listed.json() == []

    revoke = client.post(
        f"/organizations/invitations/{created['id']}/revoke",
        headers=_headers(world["owner_b"], world["org_b"]),
    )
    assert revoke.status_code == 404

    foreign = client.get(
        "/organizations/invitations",
        headers=_headers(world["owner_b"], world["org_a"]),
    )
    assert foreign.status_code == 403


def test_admin_cannot_remove_or_demote_owner(client: TestClient, world: dict):
    owner_member_id = world["memberships"]["owner"].id
    demote = client.patch(
        f"/organizations/members/{owner_member_id}/role",
        headers=_headers(world["admin"], world["org_a"]),
        json={"role": "member"},
    )
    remove = client.delete(
        f"/organizations/members/{owner_member_id}",
        headers=_headers(world["admin"], world["org_a"]),
    )
    assert demote.status_code == 403
    assert remove.status_code == 403


def test_admin_cannot_escalate_roles(client: TestClient, world: dict):
    invite_admin = client.post(
        "/organizations/invitations",
        headers=_headers(world["admin"], world["org_a"]),
        json={"email": "new-admin@example.com", "role": "admin"},
    )
    invite_owner = client.post(
        "/organizations/invitations",
        headers=_headers(world["owner"], world["org_a"]),
        json={"email": "new-owner@example.com", "role": "owner"},
    )
    promote = client.patch(
        f"/organizations/members/{world['memberships']['member'].id}/role",
        headers=_headers(world["admin"], world["org_a"]),
        json={"role": "admin"},
    )
    self_promote = client.patch(
        f"/organizations/members/{world['memberships']['admin'].id}/role",
        headers=_headers(world["admin"], world["org_a"]),
        json={"role": "owner"},
    )
    assert invite_admin.status_code == 403
    assert invite_owner.status_code == 403
    assert promote.status_code == 403
    assert self_promote.status_code == 403


def test_last_owner_cannot_be_removed_or_demoted(client: TestClient, world: dict):
    owner_member_id = world["memberships"]["owner"].id
    demote = client.patch(
        f"/organizations/members/{owner_member_id}/role",
        headers=_headers(world["owner"], world["org_a"]),
        json={"role": "admin"},
    )
    remove = client.delete(
        f"/organizations/members/{owner_member_id}",
        headers=_headers(world["owner"], world["org_a"]),
    )
    assert demote.status_code == 403
    assert remove.status_code == 403


def test_invitation_fails_if_issuer_loses_authority(client: TestClient, world: dict):
    created = _create_invite(client, world["admin"], world["org_a"])
    demote = client.patch(
        f"/organizations/members/{world['memberships']['admin'].id}/role",
        headers=_headers(world["owner"], world["org_a"]),
        json={"role": "member"},
    )
    assert demote.status_code == 200

    accept = client.post(
        "/organizations/invitations/accept",
        headers=_headers(world["invitee"]),
        json={"token": created["token"]},
    )
    assert accept.status_code == 403


def test_listing_does_not_expose_tokens(client: TestClient, world: dict):
    created = _create_invite(client, world["owner"], world["org_a"])
    listed = client.get(
        "/organizations/invitations",
        headers=_headers(world["owner"], world["org_a"]),
    )
    assert listed.status_code == 200
    assert listed.json()
    for item in listed.json():
        assert "token" not in item
        assert "token_hash" not in item
        assert created["token"] not in str(item)


def test_plaintext_token_is_not_stored(client: TestClient, world: dict):
    created = _create_invite(client, world["owner"], world["org_a"])
    db = world["db"]
    invitation = db.get(OrganizationInvitation, uuid.UUID(created["id"]))
    assert invitation is not None
    assert invitation.token_hash == hash_invitation_token(created["token"])
    assert created["token"] not in invitation.token_hash
    stored = db.scalar(select(OrganizationInvitation.token_hash))
    assert stored != created["token"]


def test_existing_membership_cannot_be_overwritten(client: TestClient, world: dict):
    resp = client.post(
        "/organizations/invitations",
        headers=_headers(world["owner"], world["org_a"]),
        json={"email": "member-a@example.com", "role": "viewer"},
    )
    assert resp.status_code == 400
    membership = world["memberships"]["member"]
    world["db"].refresh(membership)
    assert membership.role == "member"
    assert membership.status == "active"


def test_revoked_membership_blocks_access(client: TestClient, world: dict):
    removed = client.delete(
        f"/organizations/members/{world['memberships']['member'].id}",
        headers=_headers(world["owner"], world["org_a"]),
    )
    assert removed.status_code == 200
    resp = client.get(
        "/incidents",
        headers=_headers(world["member"], world["org_a"]),
    )
    assert resp.status_code == 403


def test_replacement_invitation_revokes_previous_token(client: TestClient, world: dict):
    first = _create_invite(client, world["owner"], world["org_a"])
    second = _create_invite(client, world["owner"], world["org_a"])
    assert first["token"] != second["token"]
    stale = client.post(
        "/organizations/invitations/accept",
        headers=_headers(world["invitee"]),
        json={"token": first["token"]},
    )
    assert stale.status_code == 400
    fresh = client.post(
        "/organizations/invitations/accept",
        headers=_headers(world["invitee"]),
        json={"token": second["token"]},
    )
    assert fresh.status_code == 200


def test_accept_rolls_back_when_membership_write_fails(world: dict, monkeypatch: pytest.MonkeyPatch):
    db = world["db"]
    invitation, token = create_invitation(
        db,
        organization_id=world["org_a"].id,
        email=world["invitee"].email,
        role="member",
        invited_by=world["owner"].id,
        actor_role="owner",
    )

    def _boom(*_args, **_kwargs):
        raise RuntimeError("forced membership failure")

    monkeypatch.setattr(
        "app.services.organizations.OrganizationMember",
        _boom,
    )
    with pytest.raises(RuntimeError):
        accept_invitation(
            db,
            token=token,
            user=world["invitee"],
            verified_email=world["invitee"].email,
            email_confirmed=True,
        )
    db.rollback()
    db.refresh(invitation)
    assert invitation.status == "pending"
    membership = db.scalar(
        select(OrganizationMember).where(
            OrganizationMember.organization_id == world["org_a"].id,
            OrganizationMember.user_id == world["invitee"].id,
        )
    )
    assert membership is None


def _file_session_factory(path: str) -> sessionmaker[Session]:
    engine = create_engine(
        f"sqlite:///{path}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def _fk_pragma(dbapi_connection, _record):  # type: ignore[no-untyped-def]
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


def test_concurrent_acceptance_creates_one_membership(tmp_path):
    factory = _file_session_factory(str(tmp_path / "invite-concurrency.db"))
    db = factory()
    org = _org(db, "concurrent")
    owner = _user(db, "owner-c@example.com")
    invitee = _user(db, "invitee-c@example.com")
    _member(db, org, owner, role="owner")
    db.commit()
    invitation, token = create_invitation(
        db,
        organization_id=org.id,
        email=invitee.email,
        role="member",
        invited_by=owner.id,
        actor_role="owner",
    )
    org_id = org.id
    invitee_id = invitee.id
    invitation_id = invitation.id
    db.close()

    results: list[str] = []

    def _accept() -> None:
        session = factory()
        try:
            user = session.get(UserProfile, invitee_id)
            assert user is not None
            accept_invitation(
                session,
                token=token,
                user=user,
                verified_email=user.email,
                email_confirmed=True,
            )
            results.append("accepted")
        except OrganizationError:
            results.append("rejected")
        finally:
            session.close()

    threads = [threading.Thread(target=_accept) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    session = factory()
    memberships = list(
        session.scalars(
            select(OrganizationMember).where(
                OrganizationMember.organization_id == org_id,
                OrganizationMember.user_id == invitee_id,
            )
        ).all()
    )
    stored = session.get(OrganizationInvitation, invitation_id)
    session.close()
    assert len(memberships) == 1
    assert stored is not None and stored.status == "accepted"
    assert results.count("accepted") == 1
    assert results.count("rejected") == 1


def test_concurrent_owner_removal_leaves_an_owner(tmp_path):
    factory = _file_session_factory(str(tmp_path / "owner-concurrency.db"))
    db = factory()
    org = _org(db, "owners")
    owner_one = _user(db, "owner-one@example.com")
    owner_two = _user(db, "owner-two@example.com")
    first = _member(db, org, owner_one, role="owner")
    second = _member(db, org, owner_two, role="owner")
    db.commit()
    first_id, second_id = first.id, second.id
    owner_one_id, owner_two_id = owner_one.id, owner_two.id
    org_id = org.id
    db.close()

    from app.services.organizations import remove_member

    outcomes: list[str] = []

    def _remove(actor_user_id: uuid.UUID, member_id: uuid.UUID) -> None:
        session = factory()
        try:
            actor = session.scalar(
                select(OrganizationMember).where(
                    OrganizationMember.organization_id == org_id,
                    OrganizationMember.user_id == actor_user_id,
                    OrganizationMember.status == "active",
                )
            )
            assert actor is not None
            remove_member(
                session,
                organization_id=org_id,
                member_id=member_id,
                actor=actor,
            )
            outcomes.append("removed")
        except OrganizationError:
            outcomes.append("blocked")
        finally:
            session.close()

    threads = [
        threading.Thread(target=_remove, args=(owner_one_id, second_id)),
        threading.Thread(target=_remove, args=(owner_two_id, first_id)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    session = factory()
    owners = list(
        session.scalars(
            select(OrganizationMember).where(
                OrganizationMember.organization_id == org_id,
                OrganizationMember.role == "owner",
                OrganizationMember.status == "active",
            )
        ).all()
    )
    session.close()
    assert len(owners) >= 1


def test_invitation_migration_invalidates_plaintext_tokens_without_touching_memberships():
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "migrations/versions/a7b8c9d0e1f2_secure_organization_invitations.py"
    text = source.read_text()
    upgrade = text.split("def downgrade")[0]
    assert "sha256(" in upgrade
    assert "id::text" in upgrade
    assert "status = 'revoked'" in upgrade
    assert 'drop_column("organization_invitations", "token")' in upgrade
    assert "organization_members" not in upgrade
    assert "unique=True" in upgrade
