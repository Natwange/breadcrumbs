"""Server-side lookup of a Supabase Auth user.

A standard access token includes ``email`` but not ``email_confirmed_at``.
``user_metadata`` is writable by the signed-in user, so it cannot prove that
an email address is confirmed. Confirmation comes only from the Auth server's
user record.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from app.core.config import Settings, get_settings


class EmailConfirmationError(Exception):
    """Raised when confirmed email ownership cannot be established."""


@dataclass(frozen=True)
class ConfirmedAuthIdentity:
    user_id: str
    email: str


class SupabaseAuthClient:
    """Read the authenticated user from ``GET /auth/v1/user``."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._transport = transport

    def confirmed_identity(self, access_token: str) -> ConfirmedAuthIdentity:
        if not access_token.strip():
            raise EmailConfirmationError("Email confirmation could not be established")
        base_url = (self._settings.supabase_url or "").rstrip("/")
        api_key = (self._settings.supabase_publishable_key or "").strip()
        if not base_url or not api_key:
            raise EmailConfirmationError("Email confirmation could not be established")

        try:
            with httpx.Client(timeout=10.0, transport=self._transport) as client:
                response = client.get(
                    f"{base_url}/auth/v1/user",
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "apikey": api_key,
                        "Accept": "application/json",
                    },
                )
        except httpx.HTTPError as exc:
            raise EmailConfirmationError(
                "Email confirmation could not be established"
            ) from exc

        if response.status_code != 200:
            raise EmailConfirmationError("Email confirmation could not be established")
        try:
            payload = response.json()
        except ValueError as exc:
            raise EmailConfirmationError(
                "Email confirmation could not be established"
            ) from exc
        if not isinstance(payload, dict):
            raise EmailConfirmationError("Email confirmation could not be established")

        user_id = payload.get("id")
        email = payload.get("email")
        confirmed_at = payload.get("email_confirmed_at")
        if not isinstance(user_id, str) or not user_id:
            raise EmailConfirmationError("Email confirmation could not be established")
        if not isinstance(email, str) or not email.strip():
            raise EmailConfirmationError("Email confirmation could not be established")
        if not isinstance(confirmed_at, str) or not confirmed_at.strip():
            raise EmailConfirmationError(
                "A confirmed email is required to accept an invitation"
            )
        return ConfirmedAuthIdentity(user_id=user_id, email=email.strip())


def get_supabase_auth_client() -> SupabaseAuthClient:
    return SupabaseAuthClient()
