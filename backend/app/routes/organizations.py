"""Organization tenancy routes: settings, members, invitations."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.rate_limit import rate_limit, rate_limit_user
from app.core.roles import CAN_MANAGE_ORG, CAN_READ, ROLE_OWNER
from app.deps import (
    CurrentClaims,
    CurrentMembership,
    CurrentOrganization,
    CurrentUser,
    DbSession,
    require_org_role,
)
from app.schemas.organizations import (
    InvitationAccept,
    InvitationAcceptOut,
    InvitationCreate,
    InvitationCreatedOut,
    InvitationOut,
    MemberRoleUpdate,
    OrganizationAccessOut,
    OrganizationListOut,
    OrganizationMemberOut,
    OrganizationSettingsOut,
    OrganizationSettingsUpdate,
)
from app.services import organizations as org_service
from app.services.organizations import OrganizationError, normalize_email
from app.services.supabase_auth import (
    EmailConfirmationError,
    SupabaseAuthClient,
    get_supabase_auth_client,
)

router = APIRouter(prefix="/organizations", tags=["organizations"])
_optional_bearer = HTTPBearer(auto_error=False)

_manage = require_org_role(*CAN_MANAGE_ORG)
_read = require_org_role(*CAN_READ)
_owner = require_org_role(ROLE_OWNER)


def _raise_org_error(exc: OrganizationError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.get("", response_model=OrganizationListOut)
def list_organizations(user: CurrentUser, db: DbSession) -> OrganizationListOut:
    """List every organization the authenticated user may select.

    This route does not depend on the current organization. A missing, stale,
    or unauthorized ``X-Organization-Id`` does not change the result.
    """
    rows = org_service.list_accessible_organizations(db, user.id)
    return OrganizationListOut(
        organizations=[
            OrganizationAccessOut(
                id=organization.id,
                name=organization.name,
                slug=organization.slug,
                role=role,
            )
            for organization, role in rows
        ]
    )


@router.get("/settings", response_model=OrganizationSettingsOut)
def get_settings(
    organization: CurrentOrganization,
    db: DbSession,
    _membership: Annotated[object, Depends(_read)],
) -> OrganizationSettingsOut:
    return org_service.get_or_create_settings(db, organization.id)


@router.patch("/settings", response_model=OrganizationSettingsOut)
def update_settings(
    payload: OrganizationSettingsUpdate,
    organization: CurrentOrganization,
    db: DbSession,
    _membership: Annotated[object, Depends(_manage)],
) -> OrganizationSettingsOut:
    return org_service.update_settings(
        db,
        organization.id,
        timezone=payload.timezone,
        default_severity=payload.default_severity,
        preferences=payload.preferences,
        notes=payload.notes,
    )


@router.get("/members", response_model=list[OrganizationMemberOut])
def list_members(
    organization: CurrentOrganization,
    db: DbSession,
    _membership: Annotated[object, Depends(_read)],
) -> list[OrganizationMemberOut]:
    return org_service.list_members(db, organization.id)


@router.patch("/members/{member_id}/role", response_model=OrganizationMemberOut)
def update_member_role(
    member_id: uuid.UUID,
    payload: MemberRoleUpdate,
    organization: CurrentOrganization,
    db: DbSession,
    membership: CurrentMembership,
    _authorized: Annotated[object, Depends(_manage)],
) -> OrganizationMemberOut:
    try:
        return org_service.change_member_role(
            db,
            organization_id=organization.id,
            member_id=member_id,
            new_role=payload.role,
            actor=membership,
        )
    except OrganizationError as exc:
        _raise_org_error(exc)
        raise


@router.delete("/members/{member_id}", response_model=OrganizationMemberOut)
def remove_member(
    member_id: uuid.UUID,
    organization: CurrentOrganization,
    db: DbSession,
    membership: CurrentMembership,
    _authorized: Annotated[object, Depends(_manage)],
) -> OrganizationMemberOut:
    try:
        return org_service.remove_member(
            db,
            organization_id=organization.id,
            member_id=member_id,
            actor=membership,
        )
    except OrganizationError as exc:
        _raise_org_error(exc)
        raise


@router.post(
    "/invitations",
    response_model=InvitationCreatedOut,
    status_code=status.HTTP_201_CREATED,
)
def create_invitation(
    payload: InvitationCreate,
    organization: CurrentOrganization,
    user: CurrentUser,
    db: DbSession,
    membership: CurrentMembership,
    _authorized: Annotated[object, Depends(_manage)],
    _rate_limit: Annotated[None, Depends(rate_limit("invitation_create"))] = None,
) -> InvitationCreatedOut:
    try:
        invitation, token = org_service.create_invitation(
            db,
            organization_id=organization.id,
            email=payload.email,
            role=payload.role,
            invited_by=user.id,
            actor_role=membership.role,
        )
    except OrganizationError as exc:
        _raise_org_error(exc)
        raise
    return InvitationCreatedOut(
        id=invitation.id,
        organization_id=invitation.organization_id,
        email=invitation.email,
        role=invitation.role,
        status=invitation.status,
        invited_by=invitation.invited_by,
        expires_at=invitation.expires_at,
        accepted_at=invitation.accepted_at,
        revoked_at=invitation.revoked_at,
        created_at=invitation.created_at,
        token=token,
    )


@router.get("/invitations", response_model=list[InvitationOut])
def list_invitations(
    organization: CurrentOrganization,
    db: DbSession,
    _membership: Annotated[object, Depends(_manage)],
    status_filter: str | None = None,
) -> list[InvitationOut]:
    return org_service.list_invitations(db, organization.id, status=status_filter)


@router.post("/invitations/accept", response_model=InvitationAcceptOut)
def accept_invitation(
    payload: InvitationAccept,
    user: CurrentUser,
    claims: CurrentClaims,
    db: DbSession,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_optional_bearer)],
    auth_client: Annotated[SupabaseAuthClient, Depends(get_supabase_auth_client)],
    _rate_limit: Annotated[None, Depends(rate_limit_user("invitation_accept"))] = None,
) -> InvitationAcceptOut:
    # Organization, email, and role in the body are ignored. Confirmation comes
    # from the Auth server user record, not from JWT metadata.
    if credentials is None or not credentials.credentials:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    try:
        identity = auth_client.confirmed_identity(credentials.credentials)
    except EmailConfirmationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from None
    if identity.user_id != claims.subject:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Authenticated identity could not be confirmed",
        )
    if claims.email and normalize_email(claims.email) != normalize_email(identity.email):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Authenticated identity could not be confirmed",
        )
    try:
        membership = org_service.accept_invitation(
            db,
            token=payload.token,
            user=user,
            verified_email=identity.email,
            email_confirmed=True,
        )
    except OrganizationError as exc:
        _raise_org_error(exc)
        raise
    return InvitationAcceptOut(
        organization_id=membership.organization_id,
        role=membership.role,
        status=membership.status,
    )


@router.post("/invitations/{invitation_id}/revoke", response_model=InvitationOut)
def revoke_invitation(
    invitation_id: uuid.UUID,
    organization: CurrentOrganization,
    user: CurrentUser,
    db: DbSession,
    _membership: Annotated[object, Depends(_manage)],
) -> InvitationOut:
    try:
        return org_service.revoke_invitation(
            db,
            organization_id=organization.id,
            invitation_id=invitation_id,
            actor_id=user.id,
        )
    except OrganizationError as exc:
        _raise_org_error(exc)
        raise


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
def delete_organization(
    organization: CurrentOrganization,
    user: CurrentUser,
    db: DbSession,
    _membership: Annotated[object, Depends(_owner)],
) -> None:
    org_service.soft_delete_organization(db, organization, actor_id=user.id)
