from fastapi import APIRouter

from app.deps import CurrentMembership, CurrentOrganization, CurrentUser
from app.schemas.auth import CurrentUserOut, OrganizationOut

router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/me", response_model=CurrentUserOut)
def read_current_user(
    user: CurrentUser,
    organization: CurrentOrganization,
    membership: CurrentMembership,
) -> CurrentUserOut:
    """Return the authenticated user and the organization selected for this request.

    ``role`` is the membership role in that organization, not a role from
    another organization. On first call for a new user this also provisions a
    personal organization and an owner membership (handled by ``get_current_user``).
    """
    return CurrentUserOut(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        organization=OrganizationOut.model_validate(organization),
        role=membership.role,
    )
