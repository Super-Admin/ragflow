"""Financial compliance customization package for Project II (RAGFlow).

This package isolates all bank compliance extensions (MD5 incremental sync,
regulation deprecation/superseding, RBAC pre-filtering, temporal conflict
arbitration, and FastMCP compliance server) from upstream RAGFlow core files
to keep upstream sync conflict-free with zero DB schema changes.
"""

from custom_finance.config import FINANCE_COMPLIANCE_ENABLED, is_finance_compliance_enabled

__all__ = [
    "FINANCE_COMPLIANCE_ENABLED",
    "is_finance_compliance_enabled",
]
