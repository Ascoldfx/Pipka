"""add promo_tokens and promo_token_redemptions tables

Revision ID: 0014_promo_tokens
Revises: 0013_application_identity
Create Date: 2026-10-23
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0014_promo_tokens"
down_revision = "0013_application_identity"
branch_labels = None
depends_on = None


def _indexes(bind, table: str) -> set[str]:
    return {index["name"] for index in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("promo_tokens"):
        op.create_table(
            "promo_tokens",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("code", sa.String(length=64), nullable=False),
            sa.Column("token_type", sa.String(length=20), nullable=False, server_default="credits"),
            sa.Column("credits_amount", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("max_uses", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("uses_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("target_email", sa.String(length=320), nullable=True),
            sa.Column("target_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("note", sa.String(length=255), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
            sa.Column("created_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        )
    if "ix_promo_tokens_code" not in _indexes(bind, "promo_tokens"):
        op.create_index("ix_promo_tokens_code", "promo_tokens", ["code"], unique=True)

    if not inspector.has_table("promo_token_redemptions"):
        op.create_table(
            "promo_token_redemptions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("token_id", sa.Integer(), sa.ForeignKey("promo_tokens.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("credits_granted", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("granted_vip", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("redeemed_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        )
    redemption_indexes = _indexes(bind, "promo_token_redemptions")
    if "ix_promo_token_redemptions_token_id" not in redemption_indexes:
        op.create_index("ix_promo_token_redemptions_token_id", "promo_token_redemptions", ["token_id"])
    if "ix_promo_token_redemptions_user_id" not in redemption_indexes:
        op.create_index("ix_promo_token_redemptions_user_id", "promo_token_redemptions", ["user_id"])
    if "ix_promo_token_redemptions_token_user" not in redemption_indexes:
        op.create_index(
            "ix_promo_token_redemptions_token_user",
            "promo_token_redemptions",
            ["token_id", "user_id"],
            unique=True,
        )


def downgrade() -> None:
    op.drop_index("ix_promo_token_redemptions_token_user", table_name="promo_token_redemptions")
    op.drop_index("ix_promo_token_redemptions_user_id", table_name="promo_token_redemptions")
    op.drop_index("ix_promo_token_redemptions_token_id", table_name="promo_token_redemptions")
    op.drop_table("promo_token_redemptions")
    op.drop_index("ix_promo_tokens_code", table_name="promo_tokens")
    op.drop_table("promo_tokens")
