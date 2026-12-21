"""hash invitation tokens and add revocation metadata

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-12-21 08:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a7b8c9d0e1f2"
down_revision: Union[str, None] = "f6a7b8c9d0e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "organization_invitations",
        sa.Column("token_hash", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "organization_invitations",
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )

    # Existing plaintext tokens cannot be converted into hashes without the
    # original secret having been stored. Revoke every outstanding invitation
    # instead of preserving a usable credential.
    op.execute(
        sa.text(
            """
            UPDATE organization_invitations
            SET status = 'revoked',
                revoked_at = CURRENT_TIMESTAMP,
                token_hash = encode(
                    sha256(('invalidated-invitation:' || id::text)::bytea),
                    'hex'
                )
            WHERE token_hash IS NULL
            """
        )
    )

    op.alter_column(
        "organization_invitations",
        "token_hash",
        existing_type=sa.String(length=64),
        nullable=False,
    )
    op.drop_index("ix_organization_invitations_token", table_name="organization_invitations")
    op.drop_column("organization_invitations", "token")
    op.create_index(
        "ix_organization_invitations_token_hash",
        "organization_invitations",
        ["token_hash"],
        unique=True,
    )
    op.create_index(
        "uq_org_invitation_pending_email",
        "organization_invitations",
        ["organization_id", "email"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
        sqlite_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("uq_org_invitation_pending_email", table_name="organization_invitations")
    op.drop_index(
        "ix_organization_invitations_token_hash", table_name="organization_invitations"
    )
    op.add_column(
        "organization_invitations",
        sa.Column("token", sa.String(length=255), nullable=True),
    )
    op.execute(
        sa.text(
            """
            UPDATE organization_invitations
            SET token = token_hash
            """
        )
    )
    op.alter_column(
        "organization_invitations",
        "token",
        existing_type=sa.String(length=255),
        nullable=False,
    )
    op.create_index(
        "ix_organization_invitations_token",
        "organization_invitations",
        ["token"],
        unique=True,
    )
    op.drop_column("organization_invitations", "revoked_at")
    op.drop_column("organization_invitations", "token_hash")
