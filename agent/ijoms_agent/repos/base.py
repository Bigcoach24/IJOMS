"""Shared pieces of the repositories: clock, business scope, id helpers, validation."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Final

from ..models import BUSINESS_ID_RE

Clock = Callable[[], datetime]


def utcnow() -> datetime:
    return datetime.now(UTC)


class _AllBusinesses:
    """Sentinel for the few SYSTEM reads that span every business (the worker claiming jobs, the
    scheduler finding due reminders). Must be passed explicitly: there is no default, so a missing
    business_id can never silently widen a query."""

    _instance: _AllBusinesses | None = None

    def __new__(cls) -> _AllBusinesses:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "ALL_BUSINESSES"


ALL_BUSINESSES: Final = _AllBusinesses()
BusinessScope = str | _AllBusinesses

def check_bid(business_id: object) -> str:
    """Every repo method calls this first: a business id is required and well formed."""
    if not isinstance(business_id, str) or not BUSINESS_ID_RE.fullmatch(business_id):
        raise ValueError("a valid business_id is required")
    return business_id


def check_scope(scope: object) -> str | None:
    """Returns the business id, or None for ALL_BUSINESSES."""
    if scope is ALL_BUSINESSES:
        return None
    return check_bid(scope)


def new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(6).upper()}"


def aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("datetimes must be timezone-aware (UTC)")
    return dt


def short_error(error: str | None, limit: int = 200) -> str | None:
    """Errors stored on jobs are short reasons (exception type), never payload or message text."""
    if error is None:
        return None
    return error.replace("\n", " ")[:limit]
