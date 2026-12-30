"""Financial Customization #1: MD5 incremental deduplication & regulation lifecycle.

Zero DB schema changes:
- Reuses `Document.content_hash` (indexed CharField(max_length=32)) for O(1) MD5 dedup.
- Reuses `DocMetadataService` (`meta_fields`) for regulation metadata, superseding
  lineage (`doc_status='superseded'`, `superseded_by=<new_doc_id>`), and manual
  deprecation (`doc_status='deprecated'`, `deprecated_at`, `deprecated_by`, `deprecate_reason`).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import PurePath
import re
from typing import Any

from custom_finance.config import (
    DOC_STATUS_ACTIVE,
    DOC_STATUS_DEPRECATED,
    DOC_STATUS_SUPERSEDED,
    ORG_SCOPE_ALL,
)

_VALID_DOC_STATUSES = frozenset({
    DOC_STATUS_ACTIVE,
    DOC_STATUS_SUPERSEDED,
    DOC_STATUS_DEPRECATED,
})
_DUPLICATE_SUFFIX_RE = re.compile(r"^(.*?)\(\d+\)$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_doc_service(doc_service: Any = None) -> Any:
    if doc_service is not None:
        return doc_service
    from api.db.services.document_service import DocumentService

    return DocumentService


def _get_meta_service(meta_service: Any = None) -> Any:
    if meta_service is not None:
        return meta_service
    from api.db.services.doc_metadata_service import DocMetadataService

    return DocMetadataService


def _get_field(obj: Any, field: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(field, default)
    return getattr(obj, field, default)


def _extract_single_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, (list, tuple)):
        for item in value:
            text = str(item).strip()
            if text:
                return text
        return default
    text = str(value).strip()
    return text if text else default


def _meta_value_matches(value: Any, target: str) -> bool:
    if value is None:
        return False
    if isinstance(value, (list, tuple, set)):
        return any(str(item).strip() == target for item in value if item is not None)
    return str(value).strip() == target


def _seek_stream_start(file_obj: Any) -> None:
    stream = getattr(file_obj, "stream", None)
    if stream is not None and callable(getattr(stream, "seek", None)):
        stream.seek(0)
        return
    if callable(getattr(file_obj, "seek", None)):
        file_obj.seek(0)


def _read_file_bytes_safely(file_obj: Any) -> bytes:
    """Read full raw bytes from an uploaded file object and always reset stream to 0."""
    _seek_stream_start(file_obj)
    try:
        data = file_obj.read()
        if isinstance(data, str):
            return data.encode("utf-8")
        if data is None:
            return b""
        return bytes(data)
    finally:
        _seek_stream_start(file_obj)


def _strip_duplicate_name_suffix(filename: str) -> str:
    """Convert `policy(1).pdf` back to `policy.pdf` to match pre-rename MD5 maps."""
    path = PurePath(filename)
    stem = path.stem
    suffix = "".join(path.suffixes)
    if len(path.suffixes) > 1:
        # PurePath.stem strips only the last suffix; keep matching duplicate_name behavior.
        suffix = path.suffix
    match = _DUPLICATE_SUFFIX_RE.match(stem)
    if not match:
        return filename
    base_stem = match.group(1).rstrip()
    return f"{base_stem}{suffix}" if suffix else base_stem


def _resolve_md5_for_doc(
    doc: Any,
    doc_name: str,
    md5_by_name: Mapping[str, str] | None,
    single_upload: bool = False,
) -> str:
    mapping = md5_by_name or {}
    if doc_name and doc_name in mapping:
        return str(mapping[doc_name])

    if doc_name:
        unnumbered = _strip_duplicate_name_suffix(doc_name)
        if unnumbered in mapping:
            return str(mapping[unnumbered])

    inline_md5 = _extract_single_str(_get_field(doc, "content_md5", ""))
    if inline_md5:
        return inline_md5

    if single_upload and len(mapping) == 1:
        return str(next(iter(mapping.values())))

    return ""


def _load_kb_metadata_map(kb_id: str, meta_service: Any) -> dict[str, dict[str, Any]]:
    """Fetch `{doc_id: meta_fields}` for all documents in a KB via DocMetadataService."""
    get_for_docs = getattr(meta_service, "get_metadata_for_documents", None)
    if callable(get_for_docs):
        result = get_for_docs(None, kb_id)
        if isinstance(result, dict):
            return result

    get_flatted = getattr(meta_service, "get_flatted_meta_by_kbs", None)
    get_single = getattr(meta_service, "get_document_metadata", None)
    if callable(get_flatted) and callable(get_single):
        flatted = get_flatted([kb_id]) or {}
        doc_ids: set[str] = set()
        for value_map in flatted.values():
            if isinstance(value_map, Mapping):
                for ids in value_map.values():
                    if isinstance(ids, list):
                        doc_ids.update(str(did) for did in ids if did)
        return {did: (get_single(did) or {}) for did in doc_ids}

    return {}


def compute_md5_hex(data: bytes) -> str:
    """Compute the lowercase 32-char hexadecimal MD5 digest for raw bytes."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("data must be bytes, bytearray, or memoryview")
    return hashlib.md5(data).hexdigest()


def parse_compliance_form_metadata(form_mapping: Mapping[str, Any] | None) -> dict[str, Any]:
    """Extract normalized financial compliance metadata from upload form fields.

    Supports both direct form keys (`reg_code`, `version`, `effective_date`,
    `org_scope`, `doc_status`) and an optional JSON-encoded `meta_fields` or
    `compliance_meta` form entry. Direct form keys take precedence.
    """
    source: dict[str, Any] = {}
    if form_mapping:
        for json_key in ("meta_fields", "compliance_meta"):
            raw_json = form_mapping.get(json_key)
            if isinstance(raw_json, Mapping):
                source.update(raw_json)
            elif isinstance(raw_json, str) and raw_json.strip():
                try:
                    parsed = json.loads(raw_json)
                    if isinstance(parsed, Mapping):
                        source.update(parsed)
                except (json.JSONDecodeError, TypeError):
                    logging.warning("Ignoring malformed JSON in form field %s", json_key)

        for key in ("reg_code", "version", "effective_date", "org_scope", "doc_status"):
            val = form_mapping.get(key)
            if val is not None and str(val).strip():
                source[key] = val

    result: dict[str, Any] = {}
    for opt_key in ("reg_code", "version", "effective_date"):
        val = _extract_single_str(source.get(opt_key))
        if val:
            result[opt_key] = val

    org_scope = _extract_single_str(source.get("org_scope")) or ORG_SCOPE_ALL
    raw_status = _extract_single_str(source.get("doc_status")).lower()
    if raw_status in _VALID_DOC_STATUSES:
        doc_status = raw_status
    else:
        if raw_status:
            logging.warning("Unrecognized doc_status %r; defaulting to %r", raw_status, DOC_STATUS_ACTIVE)
        doc_status = DOC_STATUS_ACTIVE

    result["org_scope"] = org_scope
    result["doc_status"] = doc_status
    return result


def check_and_filter_duplicates(
    kb_id: str,
    file_objs: list[Any],
    doc_service: Any = None,
) -> tuple[list[tuple[Any, str]], list[dict[str, Any]]]:
    """Hash uploaded files by content MD5 and filter out duplicates in the same KB.

    Each file stream is safely read and reset via `seek(0)` so downstream
    `FileService.upload_document` reads the full binary payload intact.

    Returns:
        `(new_file_objs_with_md5, skipped_records)` where:
        - `new_file_objs_with_md5` is a list of `(file_obj, md5_hex)` tuples.
        - `skipped_records` is a list of dicts describing skipped duplicate files.
    """
    svc = _get_doc_service(doc_service)
    new_file_objs_with_md5: list[tuple[Any, str]] = []
    skipped_records: list[dict[str, Any]] = []
    seen_in_batch: dict[str, str] = {}

    for file_obj in file_objs:
        filename = str(getattr(file_obj, "filename", "") or "")
        raw_bytes = _read_file_bytes_safely(file_obj)
        md5_hex = compute_md5_hex(raw_bytes)

        if md5_hex in seen_in_batch:
            skipped_records.append(
                {
                    "action": "SKIPPED_DUPLICATE",
                    "filename": filename,
                    "content_md5": md5_hex,
                    "existing_doc_id": None,
                    "existing_doc_name": seen_in_batch[md5_hex],
                    "reason": "Duplicate content MD5 within the same upload batch",
                }
            )
            continue

        existing_docs = svc.query(kb_id=kb_id, content_hash=md5_hex, status="1") or []
        valid_existing = [
            doc for doc in existing_docs if str(_get_field(doc, "status", "1")) == "1"
        ]
        if valid_existing:
            existing = valid_existing[0]
            skipped_records.append(
                {
                    "action": "SKIPPED_DUPLICATE",
                    "filename": filename,
                    "content_md5": md5_hex,
                    "existing_doc_id": str(_get_field(existing, "id", "")),
                    "existing_doc_name": str(_get_field(existing, "name", "")),
                    "reason": "Identical content MD5 already exists in dataset",
                }
            )
            continue

        seen_in_batch[md5_hex] = filename
        new_file_objs_with_md5.append((file_obj, md5_hex))

    return new_file_objs_with_md5, skipped_records


def apply_post_upload_lifecycle(
    kb_id: str,
    uploaded_docs: list[dict[str, Any]],
    md5_by_name: dict[str, str],
    compliance_meta: dict[str, Any] | None,
    doc_service: Any = None,
    meta_service: Any = None,
) -> dict[str, Any]:
    """Persist MD5 hash & compliance metadata and supersede older active regulations.

    For each newly uploaded document:
    1. Persists `Document.content_hash = md5` via `DocumentService.update_by_id`.
    2. Writes normalized compliance metadata (`content_md5`, `reg_code`, `version`,
       `effective_date`, `org_scope`, `doc_status`) via `DocMetadataService`.
    3. If `reg_code` is provided and the new doc is `active`, finds older `active`
       documents in the same `kb_id` sharing the same `reg_code` and marks them
       `doc_status='superseded'` + `superseded_by=new_doc_id` without deleting them.
    """
    doc_svc = _get_doc_service(doc_service)
    meta_svc = _get_meta_service(meta_service)

    base_meta = dict(compliance_meta or {})
    if not _extract_single_str(base_meta.get("org_scope")):
        base_meta["org_scope"] = ORG_SCOPE_ALL
    if not _extract_single_str(base_meta.get("doc_status")):
        base_meta["doc_status"] = DOC_STATUS_ACTIVE

    reg_code = _extract_single_str(base_meta.get("reg_code"))
    new_status = _extract_single_str(base_meta.get("doc_status"), DOC_STATUS_ACTIVE).lower()

    uploaded_doc_ids = {
        str(_get_field(doc, "id", ""))
        for doc in uploaded_docs
        if _get_field(doc, "id")
    }

    existing_kb_metas: dict[str, dict[str, Any]] = {}
    if reg_code and new_status == DOC_STATUS_ACTIVE:
        existing_kb_metas = _load_kb_metadata_map(kb_id, meta_svc)

    now_iso = _utc_now_iso()
    single_upload = len(uploaded_docs) == 1
    processed_doc_ids: list[str] = []
    all_superseded_ids: list[str] = []
    already_superseded: set[str] = set()
    per_doc_results: list[dict[str, Any]] = []

    for doc in uploaded_docs:
        doc_id = str(_get_field(doc, "id", ""))
        doc_name = str(_get_field(doc, "name", ""))
        if not doc_id:
            continue

        md5_hex = _resolve_md5_for_doc(doc, doc_name, md5_by_name, single_upload=single_upload)
        if md5_hex:
            doc_svc.update_by_id(doc_id, {"content_hash": md5_hex})
            if isinstance(doc, dict):
                doc["content_hash"] = md5_hex

        doc_meta = dict(base_meta)
        if md5_hex:
            doc_meta["content_md5"] = md5_hex

        meta_svc.update_document_metadata(doc_id, doc_meta)
        if isinstance(doc, dict):
            doc["meta_fields"] = dict(doc_meta)

        doc_superseded_ids: list[str] = []
        if reg_code and new_status == DOC_STATUS_ACTIVE:
            for old_doc_id, old_meta in existing_kb_metas.items():
                if not old_doc_id or old_doc_id == doc_id or old_doc_id in uploaded_doc_ids:
                    continue
                if old_doc_id in already_superseded or not isinstance(old_meta, Mapping):
                    continue
                if not _meta_value_matches(old_meta.get("reg_code"), reg_code):
                    continue
                old_status = _extract_single_str(old_meta.get("doc_status"), DOC_STATUS_ACTIVE).lower()
                if old_status != DOC_STATUS_ACTIVE:
                    continue

                updated_old_meta = dict(old_meta)
                updated_old_meta["doc_status"] = DOC_STATUS_SUPERSEDED
                updated_old_meta["superseded_by"] = doc_id
                updated_old_meta["superseded_at"] = now_iso
                meta_svc.update_document_metadata(old_doc_id, updated_old_meta)

                doc_superseded_ids.append(old_doc_id)
                all_superseded_ids.append(old_doc_id)
                already_superseded.add(old_doc_id)

        processed_doc_ids.append(doc_id)
        per_doc_results.append(
            {
                "doc_id": doc_id,
                "name": doc_name,
                "action": "SUPERSEDED" if doc_superseded_ids else "CREATED",
                "content_md5": md5_hex,
                "meta_fields": doc_meta,
                "superseded_doc_ids": doc_superseded_ids,
            }
        )

    return {
        "action": "SUPERSEDED" if all_superseded_ids else "CREATED",
        "kb_id": kb_id,
        "new_doc_id": processed_doc_ids[0] if len(processed_doc_ids) == 1 else None,
        "processed_doc_ids": processed_doc_ids,
        "superseded_doc_ids": all_superseded_ids,
        "documents": per_doc_results,
    }


def deprecate_document(
    dataset_id: str,
    document_id: str,
    operator_id: str = "",
    reason: str = "",
    doc_service: Any = None,
    meta_service: Any = None,
) -> dict[str, Any]:
    """Manually mark an existing document as deprecated without deleting it.

    Updates `meta_fields` via `DocMetadataService` with `doc_status='deprecated'`,
    `deprecated_at`, `deprecated_by`, and `deprecate_reason` while preserving all
    other compliance metadata for audit traceability.
    """
    doc_svc = _get_doc_service(doc_service)
    meta_svc = _get_meta_service(meta_service)

    docs = doc_svc.query(kb_id=dataset_id, id=document_id) or []
    if not docs:
        raise LookupError(f"Document {document_id} not found in dataset {dataset_id}")

    existing_meta: dict[str, Any] = {}
    get_single = getattr(meta_svc, "get_document_metadata", None)
    if callable(get_single):
        existing_meta = dict(get_single(document_id) or {})
    else:
        get_for_docs = getattr(meta_svc, "get_metadata_for_documents", None)
        if callable(get_for_docs):
            existing_meta = dict((get_for_docs([document_id], dataset_id) or {}).get(document_id, {}))

    previous_status = _extract_single_str(existing_meta.get("doc_status"), DOC_STATUS_ACTIVE)
    deprecated_at = _utc_now_iso()
    clean_operator = str(operator_id or "").strip()
    clean_reason = str(reason or "").strip()

    updated_meta = dict(existing_meta)
    updated_meta["doc_status"] = DOC_STATUS_DEPRECATED
    updated_meta["deprecated_at"] = deprecated_at
    updated_meta["deprecated_by"] = clean_operator
    updated_meta["deprecate_reason"] = clean_reason

    ok = meta_svc.update_document_metadata(document_id, updated_meta)
    if ok is False:
        raise RuntimeError(f"Failed to persist deprecated metadata for document {document_id}")

    return {
        "action": "DEPRECATED",
        "dataset_id": dataset_id,
        "document_id": document_id,
        "previous_status": previous_status,
        "doc_status": DOC_STATUS_DEPRECATED,
        "deprecated_at": deprecated_at,
        "deprecated_by": clean_operator,
        "deprecate_reason": clean_reason,
        "meta_fields": updated_meta,
    }


__all__ = [
    "compute_md5_hex",
    "parse_compliance_form_metadata",
    "check_and_filter_duplicates",
    "apply_post_upload_lifecycle",
    "deprecate_document",
]
