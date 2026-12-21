"""Auth-server email confirmation, independent of JWT metadata."""

from __future__ import annotations

import httpx

from app.core.config import Settings
from app.services.supabase_auth import EmailConfirmationError, SupabaseAuthClient


def _client(handler) -> SupabaseAuthClient:
    return SupabaseAuthClient(
        Settings(
            supabase_url="https://example.supabase.co",
            supabase_publishable_key="publishable-test-key",
        ),
        transport=httpx.MockTransport(handler),
    )


def test_email_confirmed_at_authorizes_identity():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/auth/v1/user"
        assert request.headers["apikey"] == "publishable-test-key"
        return httpx.Response(
            200,
            json={
                "id": "user-1",
                "email": "invitee@example.com",
                "email_confirmed_at": "2026-01-01T00:00:00Z",
                "user_metadata": {"email_verified": False},
            },
        )

    identity = _client(handler).confirmed_identity("access-token")
    assert identity.user_id == "user-1"
    assert identity.email == "invitee@example.com"


def test_user_metadata_and_missing_confirmation_are_rejected():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "user-1",
                "email": "invitee@example.com",
                "email_confirmed_at": None,
                "confirmed_at": "2026-01-01T00:00:00Z",
                "email_verified": True,
                "user_metadata": {
                    "email_verified": True,
                    "email_confirmed_at": "2026-01-01T00:00:00Z",
                },
            },
        )

    try:
        _client(handler).confirmed_identity("access-token")
        raise AssertionError("user-controlled metadata confirmed an email")
    except EmailConfirmationError as exc:
        assert "confirmed email" in str(exc)
        assert "access-token" not in str(exc)


def test_auth_lookup_failure_fails_closed():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"message": "secret access-token leaked"})

    try:
        _client(handler).confirmed_identity("access-token")
        raise AssertionError("failed lookup was treated as confirmed")
    except EmailConfirmationError as exc:
        assert str(exc) == "Email confirmation could not be established"
        assert "access-token" not in str(exc)


def test_missing_publishable_key_fails_closed():
    client = SupabaseAuthClient(
        Settings(
            supabase_url="https://example.supabase.co",
            supabase_publishable_key="",
        )
    )
    try:
        client.confirmed_identity("access-token")
        raise AssertionError("missing auth configuration was treated as confirmed")
    except EmailConfirmationError as exc:
        assert "access-token" not in str(exc)
