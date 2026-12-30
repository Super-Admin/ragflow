#
#  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#
"""Financial compliance retrieval pre-filtering and conflicting regulation chunk arbitration.

Implements Financial Customization #2:
1. RBAC & metadata forced-intersection pre-filtering (fixes document_ids bypass).
2. Multi-version regulation conflict grouping, temporal recency weighting,
   defense-in-depth status filtering, and idempotent compliance banner injection.
"""

from __future__ import annotations

import logging
import os
import re
from collections import defaultdict
from collections.abc import Callable
from typing import Any

try:
    from custom_finance.config import (
        DOC_STATUS_ACTIVE,
        DOC_STATUS_DEPRECATED,
        DOC_STATUS_SUPERSEDED,
        HISTORICAL_QUERY_PATTERN,
        LATEST_VERSION_RECENCY_BONUS,
        ORG_SCOPE_ALL,
        STATUS_WEIGHT_MAP,
        is_finance_compliance_enabled,
    )
except ImportError:  # pragma: no cover - defensive fallback before config.py lands
    DOC_STATUS_ACTIVE = "active"
    DOC_STATUS_SUPERSEDED = "superseded"
    DOC_STATUS_DEPRECATED = "deprecated"
    ORG_SCOPE_ALL = "ALL"
    STATUS_WEIGHT_MAP = {
        DOC_STATUS_ACTIVE: 1.0,
        DOC_STATUS_SUPERSEDED: 0.65,
        DOC_STATUS_DEPRECATED: 0.50,
    }
    LATEST_VERSION_RECENCY_BONUS = 0.08
    HISTORICAL_QUERY_PATTERN = re.compile(
        r"(历史|旧版|旧规|废止|修订前|原规定|对比|历次|往期|前版|修改前|作废|historical|deprecated|superseded|previous version)",
        re.IGNORECASE,
    )

    def is_finance_compliance_enabled() -> bool:
        return os.getenv("FINANCE_COMPLIANCE_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}


EMPTY_BLOCKED_DOC_ID = "-999"
DEFAULT_UNKNOWN_STATUS_WEIGHT = 0.85

logger = logging.getLogger(__name__)

_COMPLIANCE_BANNER_PREFIXES = (
    "[现行有效 |",
    "[已替代旧规 |",
    "[已废止旧规 |",
)

_DATE_SEP_RE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")
_DATE_COMPACT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")


def parse_bool_flag(value: Any, default: bool = False) -> bool:
    """Safely parse boolean request parameters (bool, int, or string)."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    return default


def is_historical_query(question: str, include_historical: bool = False) -> bool:
    """Return True when the caller explicitly requests historical docs or asks a comparison/historical question."""
    if parse_bool_flag(include_historical, default=False):
        return True
    if not question or not isinstance(question, str):
        return False
    if isinstance(HISTORICAL_QUERY_PATTERN, re.Pattern):
        return bool(HISTORICAL_QUERY_PATTERN.search(question))
    return bool(re.search(str(HISTORICAL_QUERY_PATTERN), question, re.IGNORECASE))


def _eval_meta_filters(
    metas: dict,
    filters: list[dict],
    logic: str,
    meta_filter_fn: Callable[[dict, list[dict], str], list[str]],
) -> list[str]:
    """Evaluate metadata filters safely.

    For ``logic == "and"`` with multiple conditions, evaluate each filter separately
    and intersect sets to avoid upstream ``meta_filter`` skipping an empty first clause.
    """
    if not filters:
        return []
    normalized_logic = (logic or "and").strip().lower()
    if normalized_logic == "and" and len(filters) > 1:
        matched_set: set[str] | None = None
        for single_filter in filters:
            ids = set(meta_filter_fn(metas, [single_filter], "and") or [])
            if not ids:
                return []
            matched_set = ids if matched_set is None else (matched_set & ids)
            if not matched_set:
                return []
        return sorted(matched_set or set())
    return list(meta_filter_fn(metas, filters, normalized_logic) or [])


def resolve_enforced_doc_ids(
    kb_ids: list[str],
    requested_doc_ids: list[str] | None,
    metadata_condition: dict | None,
    caller_org_id: str | None = None,
    include_historical: bool = False,
    question: str = "",
    metas_provider: Callable[[list[str]], dict] | None = None,
    meta_filter_fn: Callable[[dict, list[dict], str], list[str]] | None = None,
    convert_conditions_fn: Callable[[dict | None], list[dict]] | None = None,
) -> tuple[list[str] | None, bool]:
    """Compute enforced document IDs via strict intersection across RBAC, metadata, and status filters.

    Fixes the security bypass in ``chunk_api.py`` where supplying ``document_ids`` skipped
    ``metadata_condition`` evaluation completely.

    Returns:
        ``(resolved_doc_ids, is_empty_blocked)``:
        - ``(None, False)`` when no document restriction applies.
        - ``(doc_ids, False)`` when a non-empty allowed subset is resolved.
        - ``(["-999"], True)`` when enforced constraints or their intersection yield no allowed documents.
    """
    requested_list: list[str] | None = None
    if requested_doc_ids:
        deduped = list(dict.fromkeys(str(doc_id) for doc_id in requested_doc_ids if doc_id is not None and str(doc_id) != ""))
        if deduped:
            requested_list = deduped

    org_id = caller_org_id.strip() if isinstance(caller_org_id, str) else ""
    historical = is_historical_query(question, include_historical)
    has_user_conditions = isinstance(metadata_condition, dict) and bool(metadata_condition.get("conditions"))

    # If no metadata-backed constraint could possibly apply, return requested_doc_ids as-is.
    needs_metas = has_user_conditions or bool(org_id) or (not historical)
    if not needs_metas:
        return requested_list, False

    if metas_provider is None:
        from api.db.services.doc_metadata_service import DocMetadataService

        metas_provider = DocMetadataService.get_flatted_meta_by_kbs
    if meta_filter_fn is None or convert_conditions_fn is None:
        from common.metadata_utils import convert_conditions as _default_convert_conditions
        from common.metadata_utils import meta_filter as _default_meta_filter

        if meta_filter_fn is None:
            meta_filter_fn = _default_meta_filter
        if convert_conditions_fn is None:
            convert_conditions_fn = _default_convert_conditions

    try:
        metas = metas_provider(kb_ids) if kb_ids else {}
    except Exception as exc:  # noqa: BLE001
        if has_user_conditions or org_id:
            logger.error("[conflict_arbiter] Failed to fetch metadata for enforced filtering: %s", exc)
            return [EMPTY_BLOCKED_DOC_ID], True
        logger.warning("[conflict_arbiter] Failed to fetch metadata for default status filtering: %s", exc)
        metas = {}

    if not isinstance(metas, dict):
        metas = {}

    enforced_sets: list[set[str]] = []

    # Layer 1: Caller-supplied metadata_condition (never bypassed even if requested_doc_ids is provided)
    if has_user_conditions:
        converted_filters = convert_conditions_fn(metadata_condition) or []
        logic = str(metadata_condition.get("logic", "and") or "and")
        if converted_filters:
            matched_user_ids = _eval_meta_filters(metas, converted_filters, logic, meta_filter_fn)
            if not matched_user_ids:
                return [EMPTY_BLOCKED_DOC_ID], True
            enforced_sets.append(set(matched_user_ids))

    # Layer 2: Mandatory org_scope RBAC isolation when caller_org_id is provided
    if org_id:
        allowed_orgs = [ORG_SCOPE_ALL] if org_id.upper() == ORG_SCOPE_ALL.upper() else [ORG_SCOPE_ALL, org_id]
        org_filter = [{"key": "org_scope", "op": "in", "value": allowed_orgs}]
        matched_org_ids = list(meta_filter_fn(metas, org_filter, "and") or [])
        if not matched_org_ids:
            return [EMPTY_BLOCKED_DOC_ID], True
        enforced_sets.append(set(matched_org_ids))

    # Layer 3: Default exclusion of deprecated/superseded documents in non-historical mode
    # Applied whenever the KB tracks doc_status metadata; legacy unannotated KBs pass through safely.
    if not historical:
        status_bucket = metas.get("doc_status")
        if isinstance(status_bucket, dict) and bool(status_bucket):
            status_filter = [
                {
                    "key": "doc_status",
                    "op": "not in",
                    "value": [DOC_STATUS_DEPRECATED, DOC_STATUS_SUPERSEDED],
                }
            ]
            matched_status_ids = list(meta_filter_fn(metas, status_filter, "and") or [])
            if not matched_status_ids:
                return [EMPTY_BLOCKED_DOC_ID], True
            enforced_sets.append(set(matched_status_ids))

    if not enforced_sets:
        return requested_list, False

    allowed_set = set.intersection(*enforced_sets)
    if not allowed_set:
        return [EMPTY_BLOCKED_DOC_ID], True

    if requested_list is not None:
        intersected = [doc_id for doc_id in requested_list if doc_id in allowed_set]
        if not intersected:
            return [EMPTY_BLOCKED_DOC_ID], True
        return intersected, False

    return sorted(allowed_set), False


def _scalar_meta_str(meta: dict[str, Any], key: str) -> str:
    if not isinstance(meta, dict):
        return ""
    value = meta.get(key)
    if value is None:
        return ""
    if isinstance(value, list):
        for item in value:
            if item is not None and str(item).strip():
                return str(item).strip()
        return ""
    return str(value).strip()


def _extract_org_scope(meta: dict[str, Any]) -> str | list[str]:
    if not isinstance(meta, dict):
        return ""
    value = meta.get("org_scope")
    if value is None:
        return ""
    if isinstance(value, list):
        cleaned = [str(item).strip() for item in value if item is not None and str(item).strip()]
        if not cleaned:
            return ""
        if len(cleaned) == 1:
            return cleaned[0]
        return cleaned
    return str(value).strip()


def _normalize_date_str(date_str: str) -> str:
    if not date_str:
        return ""
    stripped = date_str.strip()
    match = _DATE_SEP_RE.match(stripped)
    if match:
        year, month, day = match.groups()
        return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
    compact = _DATE_COMPACT_RE.match(stripped)
    if compact:
        year, month, day = compact.groups()
        return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
    return stripped


def _build_status_banner(doc_status: str, effective_date: str, version: str, superseded_by: str) -> str:
    if doc_status == DOC_STATUS_ACTIVE:
        eff_label = effective_date or "未知"
        ver_label = version or "未知"
        return f"[现行有效 | 生效日: {eff_label} | 版本: {ver_label}] "
    if doc_status == DOC_STATUS_SUPERSEDED:
        replacement = superseded_by or "新版制度"
        return f"[已替代旧规 | 已被 {replacement} 替代 | 仅作历史对照] "
    if doc_status == DOC_STATUS_DEPRECATED:
        return "[已废止旧规 | 仅作历史对照] "
    return ""


def _prepend_banner_idempotent(chunk: dict[str, Any], banner: str) -> None:
    if not banner:
        return
    content_key = "content_with_weight" if ("content_with_weight" in chunk or "content" not in chunk) else "content"
    raw_content = chunk.get(content_key)
    content_text = "" if raw_content is None else str(raw_content)
    if content_text.startswith(banner) or content_text.lstrip().startswith(_COMPLIANCE_BANNER_PREFIXES):
        return
    chunk[content_key] = f"{banner}{content_text}"


def arbitrate_chunks(
    chunks: list[dict],
    question: str,
    doc_meta_map: dict[str, dict],
    include_historical: bool = False,
) -> list[dict]:
    """Arbitrate retrieved chunks across conflicting regulation versions and inject compliance metadata/banners.

    - Filters out ``deprecated`` / ``superseded`` chunks when not in historical mode (defense-in-depth).
    - Groups chunks by ``reg_code`` and identifies the latest ``effective_date`` in each conflicted family.
    - Computes ``arbitrated_score = round(min(1.0, base_similarity * status_factor + recency_bonus), 4)``.
    - Re-sorts descending by ``arbitrated_score``.
    - Attaches ``compliance_meta`` and idempotently prepends a compliance status banner to ``content_with_weight``.
    """
    if not chunks:
        return []

    meta_map = doc_meta_map if isinstance(doc_meta_map, dict) else {}
    historical = is_historical_query(question, include_historical)

    candidates: list[dict[str, Any]] = []
    family_doc_ids: dict[str, set[str]] = defaultdict(set)
    family_dates: dict[str, set[str]] = defaultdict(set)
    family_active_dates: dict[str, set[str]] = defaultdict(set)

    for idx, chunk in enumerate(chunks):
        if not isinstance(chunk, dict):
            continue
        doc_id = str(chunk.get("doc_id") or chunk.get("document_id") or "")
        raw_meta = meta_map.get(doc_id) if doc_id else None
        meta = raw_meta if isinstance(raw_meta, dict) else {}

        reg_code = _scalar_meta_str(meta, "reg_code")
        version = _scalar_meta_str(meta, "version")
        effective_date = _scalar_meta_str(meta, "effective_date")
        norm_date = _normalize_date_str(effective_date)
        doc_status = _scalar_meta_str(meta, "doc_status").lower()
        superseded_by = _scalar_meta_str(meta, "superseded_by")
        org_scope = _extract_org_scope(meta)

        # Defense-in-depth: never leak deprecated/superseded chunks in non-historical mode
        if not historical and doc_status in {DOC_STATUS_DEPRECATED, DOC_STATUS_SUPERSEDED}:
            continue

        if reg_code:
            family_doc_ids[reg_code].add(doc_id or f"__chunk_{idx}")
            if norm_date:
                family_dates[reg_code].add(norm_date)
                if doc_status == DOC_STATUS_ACTIVE:
                    family_active_dates[reg_code].add(norm_date)

        candidates.append(
            {
                "chunk": chunk,
                "reg_code": reg_code,
                "version": version,
                "effective_date": effective_date,
                "norm_date": norm_date,
                "doc_status": doc_status,
                "superseded_by": superseded_by,
                "org_scope": org_scope,
            }
        )

    if not candidates:
        return []

    # Identify conflicted reg_code families and their latest effective_date
    conflicted_latest_date: dict[str, str] = {}
    for reg_code, doc_ids_in_family in family_doc_ids.items():
        dates = family_dates.get(reg_code)
        if not dates:
            continue
        is_conflicted = len(doc_ids_in_family) > 1 or len(dates) > 1
        if is_conflicted:
            conflicted_latest_date[reg_code] = max(dates)

    scored_entries: list[tuple[dict[str, Any], str]] = []
    for item in candidates:
        orig_chunk = item["chunk"]
        updated_chunk = dict(orig_chunk)

        existing_cm = orig_chunk.get("compliance_meta")
        if isinstance(existing_cm, dict) and existing_cm.get("original_similarity") is not None:
            raw_sim = existing_cm["original_similarity"]
        else:
            raw_sim = orig_chunk.get("similarity", 0.0)
        try:
            base_similarity = float(raw_sim) if raw_sim is not None else 0.0
        except (TypeError, ValueError):
            base_similarity = 0.0

        doc_status = item["doc_status"]
        reg_code = item["reg_code"]
        norm_date = item["norm_date"]

        status_factor = float(STATUS_WEIGHT_MAP.get(doc_status, DEFAULT_UNKNOWN_STATUS_WEIGHT))
        latest_date = conflicted_latest_date.get(reg_code)
        has_active_at_latest = bool(latest_date and latest_date in family_active_dates.get(reg_code, set()))
        is_latest_in_conflicted_family = (
            bool(latest_date)
            and norm_date == latest_date
            and not (has_active_at_latest and doc_status in {DOC_STATUS_DEPRECATED, DOC_STATUS_SUPERSEDED})
        )
        recency_bonus = float(LATEST_VERSION_RECENCY_BONUS) if is_latest_in_conflicted_family else 0.0
        arbitrated_score = round(min(1.0, max(0.0, base_similarity * status_factor + recency_bonus)), 4)

        updated_chunk["compliance_meta"] = {
            "reg_code": reg_code,
            "version": item["version"],
            "effective_date": item["effective_date"],
            "doc_status": doc_status,
            "superseded_by": item["superseded_by"],
            "org_scope": item["org_scope"],
            "arbitrated_score": arbitrated_score,
            "original_similarity": round(base_similarity, 4),
        }
        updated_chunk["arbitrated_score"] = arbitrated_score

        banner = _build_status_banner(
            doc_status=doc_status,
            effective_date=item["effective_date"],
            version=item["version"],
            superseded_by=item["superseded_by"],
        )
        _prepend_banner_idempotent(updated_chunk, banner)

        scored_entries.append((updated_chunk, norm_date))

    scored_entries.sort(
        key=lambda entry: (
            entry[0]["compliance_meta"]["arbitrated_score"],
            entry[1],
            entry[0]["compliance_meta"]["original_similarity"],
        ),
        reverse=True,
    )
    return [entry[0] for entry in scored_entries]


def fetch_doc_meta_map_for_chunks(
    chunks: list[dict],
    kb_ids: list[str] | None = None,
    metadata_fetcher: Callable[[list[str], str], dict[str, dict]] | None = None,
) -> dict[str, dict]:
    """Batch-fetch document metadata for all chunks via DocMetadataService."""
    if not chunks:
        return {}

    doc_ids_by_kb: dict[str, set[str]] = defaultdict(set)
    fallback_kb_ids = [kid for kid in (kb_ids or []) if kid]

    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        doc_id = chunk.get("doc_id") or chunk.get("document_id")
        if not doc_id:
            continue
        chunk_kb = chunk.get("kb_id") or chunk.get("dataset_id")
        if isinstance(chunk_kb, (list, tuple)):
            for kid in chunk_kb:
                if kid:
                    doc_ids_by_kb[str(kid)].add(str(doc_id))
        elif chunk_kb:
            doc_ids_by_kb[str(chunk_kb)].add(str(doc_id))
        else:
            for kid in fallback_kb_ids:
                doc_ids_by_kb[str(kid)].add(str(doc_id))

    if not doc_ids_by_kb:
        return {}

    if metadata_fetcher is None:
        from api.db.services.doc_metadata_service import DocMetadataService

        metadata_fetcher = DocMetadataService.get_metadata_for_documents

    meta_map: dict[str, dict] = {}
    for kb_id, doc_ids in doc_ids_by_kb.items():
        try:
            fetched = metadata_fetcher(list(doc_ids), kb_id)
            if isinstance(fetched, dict):
                meta_map.update(fetched)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[conflict_arbiter] Failed to fetch metadata for kb_id=%s: %s", kb_id, exc)
    return meta_map
