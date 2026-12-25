import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class OrganizationSettingsOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    timezone: str
    default_severity: str | None
    preferences: dict | None
    notes: str | None


class OrganizationSettingsUpdate(BaseModel):
    timezone: str | None = None
    default_severity: str | None = None
    preferences: dict | None = None
    notes: str | None = None


class OrganizationAccessOut(BaseModel):
    """An organization the caller may select, with their role in it."""

    id: uuid.UUID
    name: str
    slug: str
    role: str


class OrganizationListOut(BaseModel):
    organizations: list[OrganizationAccessOut]


class OrganizationMemberOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user_id: uuid.UUID
    role: str
    status: str
    created_at: datetime


class InvitationCreate(BaseModel):
    email: str
    role: str = "member"


class InvitationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    email: str
    role: str
    status: str
    invited_by: uuid.UUID | None
    expires_at: datetime | None
    accepted_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


class InvitationCreatedOut(InvitationOut):
    token: str
    invitation_path: str = "/organizations/invitations/accept"


class InvitationAccept(BaseModel):
    token: str = Field(min_length=1)
    organization_id: uuid.UUID | None = None
    email: str | None = None
    role: str | None = None


class InvitationAcceptOut(BaseModel):
    organization_id: uuid.UUID
    role: str
    status: str


class MemberRoleUpdate(BaseModel):
    role: str
