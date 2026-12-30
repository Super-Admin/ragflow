"""Shared configuration and compliance constants for custom_finance modules."""

from __future__ import annotations

import os

_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def is_finance_compliance_enabled() -> bool:
    """Return True unless FINANCE_COMPLIANCE_ENABLED is explicitly disabled."""
    raw = os.getenv("FINANCE_COMPLIANCE_ENABLED")
    if raw is None:
        return True
    normalized = raw.strip().lower()
    if not normalized:
        return True
    return normalized not in _FALSE_VALUES


FINANCE_COMPLIANCE_ENABLED: bool = is_finance_compliance_enabled()

INTERNAL_HMAC_SECRET: str = os.getenv("FINANCE_INTERNAL_HMAC_SECRET") or "dev-only-change-me-in-prod"
HMAC_MAX_SKEW_SECONDS: int = 60

DOC_STATUS_ACTIVE: str = "active"
DOC_STATUS_SUPERSEDED: str = "superseded"
DOC_STATUS_DEPRECATED: str = "deprecated"

ORG_SCOPE_ALL: str = "ALL"

STATUS_WEIGHT_MAP: dict[str, float] = {
    DOC_STATUS_ACTIVE: 1.0,
    DOC_STATUS_SUPERSEDED: 0.65,
    DOC_STATUS_DEPRECATED: 0.50,
}

LATEST_VERSION_RECENCY_BONUS: float = 0.08

HISTORICAL_QUERY_PATTERN: str = r"(历史|旧版|废止|修订前|原规定|对比|以前|旧规)"

META_KEYS: tuple[str, ...] = (
    "content_md5",
    "reg_code",
    "version",
    "effective_date",
    "doc_status",
    "org_scope",
    "superseded_by",
)

__all__ = [
    "is_finance_compliance_enabled",
    "FINANCE_COMPLIANCE_ENABLED",
    "INTERNAL_HMAC_SECRET",
    "HMAC_MAX_SKEW_SECONDS",
    "DOC_STATUS_ACTIVE",
    "DOC_STATUS_SUPERSEDED",
    "DOC_STATUS_DEPRECATED",
    "ORG_SCOPE_ALL",
    "STATUS_WEIGHT_MAP",
    "LATEST_VERSION_RECENCY_BONUS",
    "HISTORICAL_QUERY_PATTERN",
    "META_KEYS",
]
