"""User ranking persistence models."""
from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Double,
    ForeignKey,
    Integer,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class UserRanking(Base):
    __tablename__ = "user_rankings"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    table_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("difficulty_tables.id", ondelete="CASCADE"),
        primary_key=True,
    )
    exp: Mapped[float] = mapped_column(Double, nullable=False, server_default="0")
    exp_level: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    rating: Mapped[float] = mapped_column(Double, nullable=False, server_default="0")
    rating_norm: Mapped[float] = mapped_column(Double, nullable=False, server_default="0")
    rating_contributions: Mapped[list | dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    exp_top_contributions: Mapped[list | dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    dan_title: Mapped[str | None] = mapped_column(String(64), nullable=True)
    calculated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    source_version: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class UserRankingRecalcState(Base):
    """Durable input-generation and pending-scope state for a user."""

    __tablename__ = "user_ranking_recalc_state"

    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    requested_version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    completed_version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    applied_version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    published_version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    dirty_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    affected_table_ids: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    force_full: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    legacy: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    last_change_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)


class RankingContentRevision(Base):
    """Per-table ranking content revision advanced by shared-content writers.

    No foreign key to ``difficulty_tables`` by design: writers lock these rows
    as their final step and must not take parent-row locks.
    """

    __tablename__ = "ranking_content_revisions"

    table_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    content_digest: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))


class UserTableRatingCheckpoint(Base):
    __tablename__ = "user_table_rating_checkpoints"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    table_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("difficulty_tables.id", ondelete="CASCADE"),
        primary_key=True,
    )
    effective_date: Mapped[date] = mapped_column(Date, primary_key=True)
    exp: Mapped[float] = mapped_column(Double, nullable=False, server_default="0")
    rating: Mapped[float] = mapped_column(Double, nullable=False, server_default="0")


class UserTableRatingUpdateDaily(Base):
    __tablename__ = "user_table_rating_update_daily"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    table_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("difficulty_tables.id", ondelete="CASCADE"),
        primary_key=True,
    )
    effective_date: Mapped[date] = mapped_column(Date, primary_key=True)
    update_count: Mapped[int] = mapped_column(SmallInteger, nullable=False)


class UserTableRatingUpdateKey(Base):
    __tablename__ = "user_table_rating_update_keys"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    table_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("difficulty_tables.id", ondelete="CASCADE"),
        primary_key=True,
    )
    effective_date: Mapped[date] = mapped_column(Date, primary_key=True)
    fumen_sha256: Mapped[str] = mapped_column(String(64), primary_key=True, server_default="")
    fumen_md5: Mapped[str] = mapped_column(String(32), primary_key=True, server_default="")


class UserRatingUpdateDaily(Base):
    __tablename__ = "user_rating_update_daily"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    effective_date: Mapped[date] = mapped_column(Date, primary_key=True)
    update_count: Mapped[int] = mapped_column(SmallInteger, nullable=False)


class UserRatingDerivedState(Base):
    __tablename__ = "user_rating_derived_state"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    table_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("difficulty_tables.id", ondelete="CASCADE"),
        primary_key=True,
    )
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    config_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    last_rebuilt_effective_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    rebuilt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    source_version: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    rating_content_revision: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
