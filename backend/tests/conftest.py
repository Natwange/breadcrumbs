"""Shared test fixtures for API tests."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import Settings, get_settings
from app.core.rate_limit import get_rate_limiter
from app.core.security import JWTVerifier
from app.db.session import get_db
from app.deps import get_verifier_dep
from app.main import app
from app.models import (
    Base,
    Organization,
    OrganizationMember,
    OrganizationSettings,
    UserProfile,
)
from app.services.supabase_auth import (
    ConfirmedAuthIdentity,
    EmailConfirmationError,
    get_supabase_auth_client,
)

TEST_SECRET = "unit-test-secret-value"
TEST_SUPABASE_URL = "https://test.supabase.co"
TEST_AUDIENCE = "authenticated"
TEST_ISSUER = f"{TEST_SUPABASE_URL}/auth/v1"


def make_token(
    subject: str,
    email: str,
    *,
    secret: str = TEST_SECRET,
    audience: str = TEST_AUDIENCE,
    issuer: str = TEST_ISSUER,
    expires_in: int = 3600,
    email_confirmed: bool = True,
    user_metadata: dict | None = None,
    lookup_unavailable: bool = False,
) -> str:
    now = datetime.now(tz=timezone.utc)
    payload = {
        "sub": subject,
        "email": email,
        "aud": audience,
        "iss": issuer,
        "role": "authenticated",
        "iat": now,
        "exp": now + timedelta(seconds=expires_in),
        # Test-only signals for the mocked Auth lookup. Production lookup
        # ignores every JWT confirmation claim.
        "test_email_confirmed_at": now.isoformat() if email_confirmed else None,
        "test_lookup_unavailable": lookup_unavailable,
    }
    if user_metadata is not None:
        payload["user_metadata"] = user_metadata
    return jwt.encode(payload, secret, algorithm="HS256")


class TestSupabaseAuthClient:
    """Stand-in for GET /auth/v1/user. Ignores user-controlled metadata."""

    def confirmed_identity(self, access_token: str) -> ConfirmedAuthIdentity:
        payload = jwt.decode(
            access_token,
            TEST_SECRET,
            algorithms=["HS256"],
            audience=TEST_AUDIENCE,
            issuer=TEST_ISSUER,
            options={"verify_exp": False},
        )
        if payload.get("test_lookup_unavailable"):
            raise EmailConfirmationError("Email confirmation could not be established")
        confirmed_at = payload.get("test_email_confirmed_at")
        if not isinstance(confirmed_at, str) or not confirmed_at:
            raise EmailConfirmationError(
                "A confirmed email is required to accept an invitation"
            )
        return ConfirmedAuthIdentity(user_id=str(payload["sub"]), email=str(payload["email"]))


def auth_headers(token: str, organization_id: uuid.UUID | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if organization_id is not None:
        headers["X-Organization-Id"] = str(organization_id)
    return headers


@pytest.fixture(autouse=True)
def _isolate_external_integrations(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Keep tests off live GitHub/Render credentials from the developer environment."""
    monkeypatch.setenv("BREADCRUMBS_GITHUB_TOKEN", "")
    monkeypatch.setenv("BREADCRUMBS_RENDER_API_KEY", "")
    monkeypatch.setenv("BREADCRUMBS_GITHUB_DEFAULT_REPO", "")
    get_settings.cache_clear()
    get_rate_limiter().reset()
    yield
    get_settings.cache_clear()
    get_rate_limiter().reset()


@pytest.fixture()
def session_factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _fk_pragma(dbapi_connection, _record):  # type: ignore[no-untyped-def]
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
    yield factory
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture()
def client(session_factory: sessionmaker[Session]) -> Iterator[TestClient]:
    def override_get_db() -> Iterator[Session]:
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    test_settings = Settings(
        supabase_url=TEST_SUPABASE_URL,
        supabase_jwt_secret=TEST_SECRET,
        supabase_jwt_audience=TEST_AUDIENCE,
    )
    verifier = JWTVerifier(test_settings)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_verifier_dep] = lambda: verifier
    app.dependency_overrides[get_supabase_auth_client] = TestSupabaseAuthClient

    with TestClient(app) as test_client:
        yield test_client

    app.dependency_overrides.clear()


@pytest.fixture()
def engine(session_factory: sessionmaker[Session]):
    """Expose the underlying engine for model-only tests."""
    return session_factory.kw["bind"]


@pytest.fixture()
def session(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Database session for direct model tests (no HTTP layer)."""
    db = session_factory()
    try:
        yield db
    finally:
        db.close()


def seed_org_member(
    db: Session,
    *,
    role: str,
    email: str | None = None,
) -> tuple[UserProfile, Organization, OrganizationMember]:
    user_id = uuid.uuid4()
    user = UserProfile(id=user_id, email=email or f"{role}@example.com")
    org = Organization(name="Acme", slug=f"acme-{user_id.hex[:8]}")
    db.add_all([user, org])
    db.flush()

    member = OrganizationMember(
        organization_id=org.id,
        user_id=user.id,
        role=role,
        status="active",
    )
    settings = OrganizationSettings(organization_id=org.id)
    db.add_all([member, settings])
    db.commit()
    return user, org, member
