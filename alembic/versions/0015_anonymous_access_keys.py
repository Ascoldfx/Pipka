"""add anonymous access_key_hash on users and clear legacy resume_text

Revision ID: 0015_anonymous_access_keys
Revises: 0014_promo_tokens
Create Date: 2026-12-29
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015_anonymous_access_keys"
down_revision = "0014_promo_tokens"
branch_labels = None
depends_on = None


def _columns(bind, table: str) -> set[str]:
    return {col["name"] for col in sa.inspect(bind).get_columns(table)}


def _indexes(bind, table: str) -> set[str]:
    return {index["name"] for index in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    bind = op.get_bind()

    if "access_key_hash" not in _columns(bind, "users"):
        op.add_column("users", sa.Column("access_key_hash", sa.String(length=64), nullable=True))

    if "ix_users_access_key_hash" not in _indexes(bind, "users"):
        op.create_index("ix_users_access_key_hash", "users", ["access_key_hash"], unique=True)

    # Purge previously stored resume texts across all profiles (including admin)
    # so scoring runs strictly on target_titles + feed filters with zero CV PII.
    if "resume_text" in _columns(bind, "user_profiles"):
        op.execute(sa.text("UPDATE user_profiles SET resume_text = NULL WHERE resume_text IS NOT NULL"))


def downgrade() -> None:
    bind = op.get_bind()
    if "ix_users_access_key_hash" in _indexes(bind, "users"):
        op.drop_index("ix_users_access_key_hash", table_name="users")
    if "access_key_hash" in _columns(bind, "users"):
        op.drop_column("users", "access_key_hash")
