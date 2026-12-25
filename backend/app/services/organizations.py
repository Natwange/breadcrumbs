"""Organization tenancy: invitations, settings, members, soft-delete."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.roles import (
    ADMIN_GRANTABLE_ROLES,
    ALL_ROLES,
    CAN_MANAGE_ORG,
    INVITABLE_ROLES,
    OWNER_GRANTABLE_ROLES,
    ROLE_ADMIN,
    ROLE_OWNER,
)
from app.models import (
    Organization,
    OrganizationInvitation,
    OrganizationMember,
    OrganizationSettings,
    UserProfile,
)
from app.services.audit import (
    AUDIT_MEMBER_INVITE_ACCEPTED,
    AUDIT_MEMBER_INVITE_REVOKED,
    AUDIT_MEMBER_INVITED,
    AUDIT_MEMBER_REMOVED,
    AUDIT_MEMBER_ROLE_CHANGED,
    record_audit,
)

INVITE_TTL = timedelta(hours=48)
INVITE_PENDING = "pending"
INVITE_ACCEPTED = "accepted"
INVITE_EXPIRED = "expired"
INVITE_REVOKED = "revoked"


class OrganizationError(Exception):
    """Domain error mapped to an HTTP response by the route layer."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def normalize_email(email: str) -> str:
    """Normalize an email for invitation matching.

    Comparison is case-insensitive and strips surrounding whitespace. No
    provider-specific rewriting is applied.
    """
    return email.strip().lower()


def hash_invitation_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_invitation_token() -> str:
    # 32 bytes = 256 bits of randomness.
    return secrets.token_urlsafe(32)


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def grantable_roles(actor_role: str) -> frozenset[str]:
    if actor_role == ROLE_OWNER:
        return OWNER_GRANTABLE_ROLES
    if actor_role == ROLE_ADMIN:
        return ADMIN_GRANTABLE_ROLES
    return frozenset()


def get_or_create_settings(db: Session, organization_id: uuid.UUID) -> OrganizationSettings:
    settings = db.scalar(
        select(OrganizationSettings).where(
            OrganizationSettings.organization_id == organization_id
        )
    )
    if settings is None:
        settings = OrganizationSettings(organization_id=organization_id)
        db.add(settings)
        db.flush()
    return settings


def update_settings(
    db: Session,
    organization_id: uuid.UUID,
    *,
    timezone: str | None = None,
    default_severity: str | None = None,
    preferences: dict | None = None,
    notes: str | None = None,
) -> OrganizationSettings:
    settings = get_or_create_settings(db, organization_id)
    if timezone is not None:
        settings.timezone = timezone
    if default_severity is not None:
        settings.default_severity = default_severity
    if preferences is not None:
        settings.preferences = preferences
    if notes is not None:
        settings.notes = notes
    db.commit()
    db.refresh(settings)
    return settings


def soft_delete_organization(
    db: Session,
    organization: Organization,
    actor_id: uuid.UUID,
) -> Organization:
    """Mark an organization as deleted without removing rows."""
    organization.deleted_at = _now()
    record_audit(
        db,
        organization_id=organization.id,
        action="organization_deleted",
        actor_id=actor_id,
        resource_type="organization",
        resource_id=organization.id,
    )
    db.commit()
    db.refresh(organization)
    return organization


def _lock_active_owners(db: Session, organization_id: uuid.UUID) -> list[OrganizationMember]:
    stmt = (
        select(OrganizationMember)
        .where(
            OrganizationMember.organization_id == organization_id,
            OrganizationMember.role == ROLE_OWNER,
            OrganizationMember.status == "active",
        )
        .with_for_update()
    )
    return list(db.scalars(stmt).all())


def _expire_if_needed(invitation: OrganizationInvitation, now: datetime) -> None:
    expires_at = _as_utc(invitation.expires_at)
    if invitation.status == INVITE_PENDING and expires_at is not None and expires_at <= now:
        invitation.status = INVITE_EXPIRED


def _revoke_pending_for_email(
    db: Session,
    *,
    organization_id: uuid.UUID,
    email: str,
    now: datetime,
) -> None:
    pending = list(
        db.scalars(
            select(OrganizationInvitation)
            .where(
                OrganizationInvitation.organization_id == organization_id,
                OrganizationInvitation.email == email,
                OrganizationInvitation.status == INVITE_PENDING,
            )
            .with_for_update()
        ).all()
    )
    for invitation in pending:
        invitation.status = INVITE_REVOKED
        invitation.revoked_at = now


def create_invitation(
    db: Session,
    *,
    organization_id: uuid.UUID,
    email: str,
    role: str,
    invited_by: uuid.UUID,
    actor_role: str,
) -> tuple[OrganizationInvitation, str]:
    if role not in ALL_ROLES:
        raise OrganizationError(f"Invalid role: {role}")
    if role not in INVITABLE_ROLES:
        raise OrganizationError("Invitations cannot grant the owner role", status_code=403)
    if role not in grantable_roles(actor_role):
        raise OrganizationError("Cannot grant a role above your authority", status_code=403)

    normalized = normalize_email(email)
    if not normalized or "@" not in normalized:
        raise OrganizationError("A valid email address is required")

    existing_user = db.scalar(
        select(UserProfile).where(func.lower(UserProfile.email) == normalized)
    )
    if existing_user is not None:
        membership = db.scalar(
            select(OrganizationMember).where(
                OrganizationMember.organization_id == organization_id,
                OrganizationMember.user_id == existing_user.id,
                OrganizationMember.status == "active",
            )
        )
        if membership is not None:
            raise OrganizationError("User is already an active member of this organization")

    now = _now()
    _revoke_pending_for_email(
        db, organization_id=organization_id, email=normalized, now=now
    )

    plaintext = generate_invitation_token()
    invitation = OrganizationInvitation(
        organization_id=organization_id,
        email=normalized,
        role=role,
        status=INVITE_PENDING,
        token_hash=hash_invitation_token(plaintext),
        invited_by=invited_by,
        expires_at=now + INVITE_TTL,
    )
    db.add(invitation)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise OrganizationError(
            "An active invitation already exists for this email",
            status_code=409,
        ) from exc
    record_audit(
        db,
        organization_id=organization_id,
        action=AUDIT_MEMBER_INVITED,
        actor_id=invited_by,
        resource_type="organization_invitation",
        resource_id=invitation.id,
        metadata={"email": invitation.email, "role": role},
    )
    db.commit()
    db.refresh(invitation)
    return invitation, plaintext


def list_invitations(
    db: Session, organization_id: uuid.UUID, *, status: str | None = None
) -> list[OrganizationInvitation]:
    now = _now()
    stmt = select(OrganizationInvitation).where(
        OrganizationInvitation.organization_id == organization_id
    )
    invitations = list(db.scalars(stmt.order_by(OrganizationInvitation.created_at.desc())).all())
    changed = False
    for invitation in invitations:
        previous = invitation.status
        _expire_if_needed(invitation, now)
        if invitation.status != previous:
            changed = True
    if changed:
        db.commit()
    if status:
        invitations = [invitation for invitation in invitations if invitation.status == status]
    return invitations


def revoke_invitation(
    db: Session,
    *,
    organization_id: uuid.UUID,
    invitation_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> OrganizationInvitation:
    invitation = db.scalar(
        select(OrganizationInvitation)
        .where(
            OrganizationInvitation.id == invitation_id,
            OrganizationInvitation.organization_id == organization_id,
        )
        .with_for_update()
    )
    if invitation is None:
        raise OrganizationError("Invitation not found", status_code=404)

    now = _now()
    _expire_if_needed(invitation, now)
    if invitation.status != INVITE_PENDING:
        raise OrganizationError("Only pending invitations can be revoked")

    invitation.status = INVITE_REVOKED
    invitation.revoked_at = now
    record_audit(
        db,
        organization_id=organization_id,
        action=AUDIT_MEMBER_INVITE_REVOKED,
        actor_id=actor_id,
        resource_type="organization_invitation",
        resource_id=invitation.id,
        metadata={"email": invitation.email},
    )
    db.commit()
    db.refresh(invitation)
    return invitation


def _inviter_still_authorized(
    db: Session, organization_id: uuid.UUID, invited_by: uuid.UUID | None
) -> bool:
    if invited_by is None:
        return False
    membership = db.scalar(
        select(OrganizationMember)
        .where(
            OrganizationMember.organization_id == organization_id,
            OrganizationMember.user_id == invited_by,
            OrganizationMember.status == "active",
        )
        .with_for_update()
    )
    return membership is not None and membership.role in CAN_MANAGE_ORG


def accept_invitation(
    db: Session,
    *,
    token: str,
    user: UserProfile,
    verified_email: str | None,
    email_confirmed: bool,
) -> OrganizationMember:
    if not token or not token.strip():
        raise OrganizationError("Invitation token is required")
    if not email_confirmed:
        raise OrganizationError("A confirmed email is required to accept an invitation", status_code=403)
    if not verified_email:
        raise OrganizationError("Authenticated email is required", status_code=403)

    token_hash = hash_invitation_token(token.strip())
    invitation = db.scalar(
        select(OrganizationInvitation)
        .where(OrganizationInvitation.token_hash == token_hash)
        .with_for_update()
    )
    if invitation is None:
        raise OrganizationError("Invitation is invalid", status_code=404)

    now = _now()
    _expire_if_needed(invitation, now)
    if invitation.status == INVITE_EXPIRED:
        db.commit()
        raise OrganizationError("Invitation has expired")
    if invitation.status == INVITE_REVOKED:
        raise OrganizationError("Invitation has been revoked")
    if invitation.status == INVITE_ACCEPTED:
        raise OrganizationError("Invitation has already been accepted")
    if invitation.status != INVITE_PENDING:
        raise OrganizationError("Invitation is not pending")

    if normalize_email(verified_email) != invitation.email:
        raise OrganizationError("Invitation email does not match the authenticated user", status_code=403)

    organization = db.scalar(
        select(Organization).where(Organization.id == invitation.organization_id)
    )
    if organization is None or organization.deleted_at is not None:
        raise OrganizationError("Organization is not active", status_code=403)

    if not _inviter_still_authorized(db, invitation.organization_id, invitation.invited_by):
        raise OrganizationError(
            "Invitation issuer no longer has authority to invite members",
            status_code=403,
        )

    membership = db.scalar(
        select(OrganizationMember)
        .where(
            OrganizationMember.organization_id == invitation.organization_id,
            OrganizationMember.user_id == user.id,
        )
        .with_for_update()
    )
    if membership is not None and membership.status == "active":
        raise OrganizationError("Existing membership cannot be overwritten by an invitation")

    try:
        consumed = db.execute(
            update(OrganizationInvitation)
            .where(
                OrganizationInvitation.id == invitation.id,
                OrganizationInvitation.status == INVITE_PENDING,
            )
            .values(status=INVITE_ACCEPTED, accepted_at=now)
        )
        if consumed.rowcount != 1:
            raise OrganizationError("Invitation has already been accepted")

        if membership is None:
            membership = OrganizationMember(
                organization_id=invitation.organization_id,
                user_id=user.id,
                role=invitation.role,
                status="active",
            )
            db.add(membership)
        else:
            membership.status = "active"
            membership.role = invitation.role

        record_audit(
            db,
            organization_id=invitation.organization_id,
            action=AUDIT_MEMBER_INVITE_ACCEPTED,
            actor_id=user.id,
            resource_type="organization_invitation",
            resource_id=invitation.id,
            metadata={"role": invitation.role},
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(membership)
    return membership


def change_member_role(
    db: Session,
    *,
    organization_id: uuid.UUID,
    member_id: uuid.UUID,
    new_role: str,
    actor: OrganizationMember,
) -> OrganizationMember:
    if new_role not in ALL_ROLES:
        raise OrganizationError(f"Invalid role: {new_role}")
    if new_role not in grantable_roles(actor.role):
        raise OrganizationError("Cannot grant a role above your authority", status_code=403)

    _lock_active_owners(db, organization_id)
    member = db.scalar(
        select(OrganizationMember)
        .where(
            OrganizationMember.id == member_id,
            OrganizationMember.organization_id == organization_id,
            OrganizationMember.status == "active",
        )
        .with_for_update()
    )
    if member is None:
        raise OrganizationError("Member not found", status_code=404)
    if member.role == ROLE_OWNER and actor.role != ROLE_OWNER:
        raise OrganizationError("Administrators cannot modify owners", status_code=403)
    if member.user_id == actor.user_id and new_role not in grantable_roles(actor.role):
        raise OrganizationError("Cannot assign yourself an unauthorized role", status_code=403)

    if member.role == ROLE_OWNER and new_role != ROLE_OWNER:
        owners = _lock_active_owners(db, organization_id)
        if len(owners) <= 1:
            raise OrganizationError("The last active owner cannot be demoted", status_code=403)

    old_role = member.role
    member.role = new_role
    db.flush()
    remaining_owners = db.scalar(
        select(func.count())
        .select_from(OrganizationMember)
        .where(
            OrganizationMember.organization_id == organization_id,
            OrganizationMember.role == ROLE_OWNER,
            OrganizationMember.status == "active",
        )
    )
    if not remaining_owners:
        db.rollback()
        raise OrganizationError("The last active owner cannot be demoted", status_code=403)

    record_audit(
        db,
        organization_id=organization_id,
        action=AUDIT_MEMBER_ROLE_CHANGED,
        actor_id=actor.user_id,
        resource_type="organization_member",
        resource_id=member.id,
        metadata={"user_id": str(member.user_id), "from": old_role, "to": new_role},
    )
    db.commit()
    db.refresh(member)
    return member


def remove_member(
    db: Session,
    *,
    organization_id: uuid.UUID,
    member_id: uuid.UUID,
    actor: OrganizationMember,
) -> OrganizationMember:
    _lock_active_owners(db, organization_id)
    member = db.scalar(
        select(OrganizationMember)
        .where(
            OrganizationMember.id == member_id,
            OrganizationMember.organization_id == organization_id,
            OrganizationMember.status == "active",
        )
        .with_for_update()
    )
    if member is None:
        raise OrganizationError("Member not found", status_code=404)
    if member.role == ROLE_OWNER and actor.role != ROLE_OWNER:
        raise OrganizationError("Administrators cannot remove owners", status_code=403)
    if member.role == ROLE_OWNER:
        owners = _lock_active_owners(db, organization_id)
        if len(owners) <= 1:
            raise OrganizationError("The last active owner cannot be removed", status_code=403)

    member.status = "removed"
    db.flush()
    remaining_owners = db.scalar(
        select(func.count())
        .select_from(OrganizationMember)
        .where(
            OrganizationMember.organization_id == organization_id,
            OrganizationMember.role == ROLE_OWNER,
            OrganizationMember.status == "active",
        )
    )
    if not remaining_owners:
        db.rollback()
        raise OrganizationError("The last active owner cannot be removed", status_code=403)

    record_audit(
        db,
        organization_id=organization_id,
        action=AUDIT_MEMBER_REMOVED,
        actor_id=actor.user_id,
        resource_type="organization_member",
        resource_id=member.id,
        metadata={"user_id": str(member.user_id), "role": member.role},
    )
    db.commit()
    db.refresh(member)
    return member


def list_accessible_organizations(
    db: Session, user_id: uuid.UUID
) -> list[tuple[Organization, str]]:
    """Return the user's active organizations and the role in each.

    The query is scoped by the authenticated user id. It ignores
    ``X-Organization-Id``. Removed memberships and deleted organizations are
    excluded. Order matches the default organization selection: earliest
    active membership first.
    """
    rows = db.execute(
        select(Organization, OrganizationMember.role)
        .join(
            OrganizationMember,
            OrganizationMember.organization_id == Organization.id,
        )
        .where(
            OrganizationMember.user_id == user_id,
            OrganizationMember.status == "active",
            Organization.deleted_at.is_(None),
        )
        .order_by(OrganizationMember.created_at.asc(), Organization.id.asc())
    ).all()
    return [(organization, role) for organization, role in rows]


def list_members(db: Session, organization_id: uuid.UUID) -> list[OrganizationMember]:
    stmt = (
        select(OrganizationMember)
        .where(
            OrganizationMember.organization_id == organization_id,
            OrganizationMember.status == "active",
        )
        .order_by(OrganizationMember.created_at.asc())
    )
    return list(db.scalars(stmt).all())
