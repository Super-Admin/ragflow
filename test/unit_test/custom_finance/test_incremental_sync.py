"""Unit tests for Financial Customization #1: MD5 incremental sync & lifecycle."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

from custom_finance import config as finance_config
from custom_finance.incremental_sync import (
    apply_post_upload_lifecycle,
    check_and_filter_duplicates,
    compute_md5_hex,
    deprecate_document,
    parse_compliance_form_metadata,
)


class _FakeUploadFile:
    """Minimal Quart/Werkzeug FileStorage-like object backed by BytesIO."""

    def __init__(self, filename: str, content: bytes):
        self.filename = filename
        self.stream = io.BytesIO(content)

    def read(self, size: int = -1) -> bytes:
        return self.stream.read(size)

    def seek(self, offset: int, whence: int = 0) -> int:
        return self.stream.seek(offset, whence)

    def tell(self) -> int:
        return self.stream.tell()


class _InMemoryDocumentService:
    """In-memory fake for DocumentService verifying zero deletions and MD5 indexing."""

    def __init__(self):
        self.docs: dict[str, dict] = {}
        self.deleted_ids: list[str] = []

    def add_doc(
        self,
        doc_id: str,
        kb_id: str,
        name: str,
        content_hash: str = "",
        status: str = "1",
    ) -> dict:
        row = {
            "id": doc_id,
            "kb_id": kb_id,
            "name": name,
            "content_hash": content_hash,
            "status": status,
        }
        self.docs[doc_id] = row
        return row

    def query(self, **kwargs):
        results = []
        for row in self.docs.values():
            matched = True
            for key, val in kwargs.items():
                if val is not None and row.get(key) != val:
                    matched = False
                    break
            if matched:
                results.append(SimpleNamespace(**row))
        return results

    def update_by_id(self, doc_id: str, data: dict) -> int:
        if doc_id not in self.docs:
            return 0
        self.docs[doc_id].update(data)
        return 1

    def delete_by_id(self, doc_id: str) -> int:
        self.deleted_ids.append(doc_id)
        return 1 if self.docs.pop(doc_id, None) is not None else 0


class _InMemoryMetadataService:
    """In-memory fake for DocMetadataService."""

    def __init__(self, doc_service: _InMemoryDocumentService):
        self._doc_service = doc_service
        self.meta_by_doc_id: dict[str, dict] = {}
        self.update_calls: list[tuple[str, dict]] = []

    def update_document_metadata(self, doc_id: str, meta_fields: dict) -> bool:
        copied = dict(meta_fields)
        self.meta_by_doc_id[doc_id] = copied
        self.update_calls.append((doc_id, copied))
        return True

    def get_document_metadata(self, doc_id: str) -> dict:
        return dict(self.meta_by_doc_id.get(doc_id, {}))

    def get_metadata_for_documents(self, doc_ids, kb_id: str) -> dict[str, dict]:
        result = {}
        for doc_id, meta in self.meta_by_doc_id.items():
            doc = self._doc_service.docs.get(doc_id)
            if not doc or doc.get("kb_id") != kb_id:
                continue
            if doc_ids is not None and doc_id not in doc_ids:
                continue
            result[doc_id] = dict(meta)
        return result


class _PassthroughManager:
    def __init__(self):
        self.routes: dict[tuple[str, tuple[str, ...]], object] = {}

    def route(self, rule: str, methods=None, **_kwargs):
        method_tuple = tuple(methods or ("GET",))

        def decorator(func):
            self.routes[(rule, method_tuple)] = func
            return func

        return decorator


def _stub_module(monkeypatch, name: str, **attrs):
    mod = ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    monkeypatch.setitem(sys.modules, name, mod)
    return mod


def _load_document_api(
    monkeypatch,
    *,
    doc_service: _InMemoryDocumentService,
    meta_service: _InMemoryMetadataService,
    upload_calls: list,
    accessible: bool = True,
    form_data: dict | None = None,
    file_objs: list | None = None,
    json_body: dict | None = None,
    query_args: dict | None = None,
):
    """Load api/apps/restful_apis/document_api.py with minimal in-memory stubs."""

    class _FakeFiles:
        def __init__(self, items):
            self._items = items

        def __contains__(self, key):
            return key == "file" and self._items is not None

        def getlist(self, key):
            return list(self._items) if key == "file" and self._items else []

        def get(self, key):
            return self._items[0] if key == "file" and self._items else None

    class _FakeRequest:
        def __init__(self):
            self.args = dict(query_args or {})

        @property
        def form(self):
            async def _get_form():
                return dict(form_data or {})

            return _get_form()

        @property
        def files(self):
            async def _get_files():
                return _FakeFiles(file_objs)

            return _get_files()

    fake_request = _FakeRequest()

    def _fake_upload_document(kb, incoming_files, tenant_id, **_kwargs):
        upload_calls.append((kb.id, [f.filename for f in incoming_files], tenant_id))
        created = []
        for idx, file_obj in enumerate(incoming_files, start=1):
            blob = file_obj.read()
            existing_names = {d["name"] for d in doc_service.docs.values() if d["kb_id"] == kb.id}
            name = file_obj.filename
            if name in existing_names:
                p = Path(name)
                name = f"{p.stem}(1){p.suffix}"
            doc_id = f"doc_{len(doc_service.docs) + idx}"
            row = doc_service.add_doc(
                doc_id=doc_id,
                kb_id=kb.id,
                name=name,
                content_hash="xxhash_placeholder",
                status="1",
            )
            doc_payload = {
                "id": row["id"],
                "kb_id": kb.id,
                "name": name,
                "size": len(blob),
                "content_hash": row["content_hash"],
            }
            created.append((doc_payload, blob))
        return [], created

    async def _thread_pool_exec(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def _get_request_json():
        return dict(json_body or {})

    _stub_module(
        monkeypatch,
        "quart",
        request=fake_request,
        make_response=lambda x: x,
        send_file=lambda *a, **k: None,
    )
    _stub_module(monkeypatch, "peewee", OperationalError=RuntimeError)
    _stub_module(monkeypatch, "pydantic", ValidationError=ValueError)
    _stub_module(monkeypatch, "api.apps", login_required=lambda fn: fn)
    _stub_module(monkeypatch, "api.constants", FILE_NAME_LEN_LIMIT=255, IMG_BASE64_PREFIX="")
    _stub_module(
        monkeypatch,
        "api.apps.services.document_api_service",
        validate_document_update_fields=lambda *a, **k: (None, None),
        map_doc_keys=lambda doc: dict(doc),
        map_doc_keys_with_run_status=lambda doc, run_status="0": {**dict(doc), "run": "UNSTART"},
        update_document_name_only=lambda *a, **k: None,
        update_chunk_method=lambda *a, **k: None,
        update_document_status_only=lambda *a, **k: None,
        reset_document_for_reparse=lambda *a, **k: None,
    )
    _stub_module(
        monkeypatch,
        "api.db",
        VALID_FILE_TYPES=set(),
        FileType=SimpleNamespace(VISUAL="visual", AURAL="aural", OTHER=SimpleNamespace(value="other"), VIRTUAL="virtual"),
    )
    _stub_module(monkeypatch, "api.db.services", duplicate_name=lambda *_a, **k: k["name"])
    _stub_module(monkeypatch, "api.db.services.doc_metadata_service", DocMetadataService=meta_service)
    _stub_module(monkeypatch, "api.db.db_models", Task=SimpleNamespace())
    _stub_module(monkeypatch, "api.db.services.document_service", DocumentService=doc_service)
    _stub_module(monkeypatch, "api.db.services.file2document_service", File2DocumentService=SimpleNamespace())
    _stub_module(
        monkeypatch,
        "api.db.services.file_service",
        FileService=SimpleNamespace(upload_document=_fake_upload_document),
    )
    _stub_module(
        monkeypatch,
        "api.db.services.knowledgebase_service",
        KnowledgebaseService=SimpleNamespace(
            accessible=lambda kb_id, user_id: accessible,
            query=lambda **_k: [SimpleNamespace(id="kb_1")] if accessible else [],
            get_by_id=lambda kb_id: (True, SimpleNamespace(id=kb_id, tenant_id="tenant_1")),
        ),
    )
    _stub_module(
        monkeypatch,
        "api.common.check_team_permission",
        check_kb_team_permission=lambda _kb, _tid: accessible,
    )
    _stub_module(
        monkeypatch,
        "api.db.services.task_service",
        TaskService=SimpleNamespace(),
        cancel_all_task_of=lambda *_a, **_k: None,
    )
    _stub_module(
        monkeypatch,
        "api.utils.api_utils",
        construct_json_result=lambda code=0, message="", data=None: {"code": code, "message": message, "data": data},
        get_data_error_result=lambda code=102, message="err": {"code": code, "message": message},
        get_error_data_result=lambda message="err", code=102: {"code": code, "message": message},
        get_result=lambda code=0, message="", data=None, total=None: {"code": code, "data": data} if code == 0 else {"code": code, "message": message},
        get_json_result=lambda code=0, message="", data=None: {"code": code, "message": message, "data": data},
        server_error_response=lambda exc: {"code": 500, "message": str(exc)},
        add_tenant_id_to_kwargs=lambda fn: fn,
        get_request_json=_get_request_json,
        get_error_argument_result=lambda message="arg err": {"code": 101, "message": message},
        check_duplicate_ids=lambda ids, _label="": (ids, []),
    )
    _stub_module(monkeypatch, "api.utils.pagination_utils", validate_rest_api_page_size=lambda *_a, **_k: None)
    _stub_module(
        monkeypatch,
        "api.utils.validation_utils",
        UpdateDocumentReq=dict,
        format_validation_error_message=str,
        validate_and_parse_json_request=lambda *_a, **_k: ({}, None),
        DeleteDocumentReq=dict,
    )
    _stub_module(monkeypatch, "common", settings=SimpleNamespace(STORAGE_IMPL=SimpleNamespace()))
    _stub_module(
        monkeypatch,
        "common.constants",
        ParserType=SimpleNamespace(
            PICTURE=SimpleNamespace(value="picture"),
            AUDIO=SimpleNamespace(value="audio"),
            PRESENTATION=SimpleNamespace(value="presentation"),
            EMAIL=SimpleNamespace(value="email"),
        ),
        RetCode=SimpleNamespace(
            SUCCESS=0,
            ARGUMENT_ERROR=101,
            DATA_ERROR=102,
            OPERATING_ERROR=103,
            AUTHENTICATION_ERROR=109,
            SERVER_ERROR=500,
        ),
        TaskStatus=SimpleNamespace(),
        SANDBOX_ARTIFACT_BUCKET="",
    )
    _stub_module(
        monkeypatch,
        "common.metadata_utils",
        convert_conditions=lambda x: x,
        meta_filter=lambda *_a, **_k: [],
        turn2jsonschema=lambda x: x,
    )
    _stub_module(
        monkeypatch,
        "common.misc_utils",
        get_uuid=lambda: "uuid-1",
        thread_pool_exec=_thread_pool_exec,
    )
    _stub_module(monkeypatch, "api.utils.file_utils", filename_type=lambda _n: "pdf", thumbnail=lambda *_a: "")
    _stub_module(
        monkeypatch,
        "api.utils.web_utils",
        CONTENT_TYPE_MAP={},
        html2pdf=lambda _u: b"",
        is_valid_url=lambda _u: True,
        apply_safe_file_response_headers=lambda *_a, **_k: None,
    )
    _stub_module(monkeypatch, "common.ssrf_guard", assert_url_is_safe=lambda _u: None)
    _stub_module(monkeypatch, "rag.nlp", search=SimpleNamespace())

    repo_root = Path(__file__).resolve().parents[3]
    module_path = repo_root / "api" / "apps" / "restful_apis" / "document_api.py"
    spec = importlib.util.spec_from_file_location("test_custom_finance_document_api", module_path)
    module = importlib.util.module_from_spec(spec)
    module.manager = _PassthroughManager()
    monkeypatch.setitem(sys.modules, "test_custom_finance_document_api", module)
    spec.loader.exec_module(module)
    return module


class TestFinanceConfig:
    """Verify shared config symbols and feature flag semantics."""

    def test_required_exports_and_defaults(self):
        assert finance_config.HMAC_MAX_SKEW_SECONDS == 60
        assert finance_config.DOC_STATUS_ACTIVE == "active"
        assert finance_config.DOC_STATUS_SUPERSEDED == "superseded"
        assert finance_config.DOC_STATUS_DEPRECATED == "deprecated"
        assert finance_config.ORG_SCOPE_ALL == "ALL"
        assert finance_config.STATUS_WEIGHT_MAP == {
            "active": 1.0,
            "superseded": 0.65,
            "deprecated": 0.50,
        }
        assert finance_config.LATEST_VERSION_RECENCY_BONUS == 0.08
        assert finance_config.HISTORICAL_QUERY_PATTERN == r"(历史|旧版|废止|修订前|原规定|对比|以前|旧规)"
        assert finance_config.META_KEYS == (
            "content_md5",
            "reg_code",
            "version",
            "effective_date",
            "doc_status",
            "org_scope",
            "superseded_by",
        )
        assert isinstance(finance_config.INTERNAL_HMAC_SECRET, str) and finance_config.INTERNAL_HMAC_SECRET

    def test_feature_flag_env_toggle(self, monkeypatch):
        monkeypatch.delenv("FINANCE_COMPLIANCE_ENABLED", raising=False)
        assert finance_config.is_finance_compliance_enabled() is True

        for truthy in ("1", "true", "YES", "on"):
            monkeypatch.setenv("FINANCE_COMPLIANCE_ENABLED", truthy)
            assert finance_config.is_finance_compliance_enabled() is True

        for falsy in ("0", "false", "FALSE", "no", "No", "off"):
            monkeypatch.setenv("FINANCE_COMPLIANCE_ENABLED", falsy)
            assert finance_config.is_finance_compliance_enabled() is False


class TestIncrementalSyncLifecycle:
    """Cover all 4 compliance document lifecycle scenarios."""

    def test_compute_md5_and_parse_form_metadata(self):
        payload = b"bank-compliance-clause-2026"
        assert compute_md5_hex(payload) == hashlib.md5(payload).hexdigest()
        with pytest.raises(TypeError):
            compute_md5_hex("not-bytes")  # type: ignore[arg-type]

        defaults = parse_compliance_form_metadata({})
        assert defaults == {"org_scope": "ALL", "doc_status": "active"}

        parsed = parse_compliance_form_metadata(
            {
                "meta_fields": '{"reg_code": "OLD-CODE", "version": "v1.0", "org_scope": "ORG_HZ_002"}',
                "reg_code": " BANK-ANTI-FRAUD-CTRL ",
                "effective_date": "2026-01-01",
            }
        )
        assert parsed == {
            "reg_code": "BANK-ANTI-FRAUD-CTRL",
            "version": "v1.0",
            "effective_date": "2026-01-01",
            "org_scope": "ORG_HZ_002",
            "doc_status": "active",
        }

    def test_scenario_1_first_upload_hashes_resets_stream_and_writes_metadata(self):
        doc_svc = _InMemoryDocumentService()
        meta_svc = _InMemoryMetadataService(doc_svc)
        raw_bytes = b"Commercial Bank Compliance Regulation 2024 v1"
        expected_md5 = compute_md5_hex(raw_bytes)
        upload_file = _FakeUploadFile("anti_fraud_2024.pdf", raw_bytes)

        # Simulate stream already moved partway; dedup check must still hash full content and reset to 0.
        upload_file.read(5)
        new_entries, skipped = check_and_filter_duplicates("kb_bank", [upload_file], doc_service=doc_svc)

        assert skipped == []
        assert len(new_entries) == 1
        assert new_entries[0][1] == expected_md5
        assert upload_file.tell() == 0
        assert upload_file.read() == raw_bytes

        uploaded_doc = doc_svc.add_doc("doc_v1", "kb_bank", "anti_fraud_2024.pdf", content_hash="xxhash_old")
        compliance_meta = parse_compliance_form_metadata(
            {
                "reg_code": "BANK-ANTI-FRAUD-CTRL",
                "version": "v2024.1",
                "effective_date": "2024-01-01",
                "org_scope": "ALL",
            }
        )
        lifecycle = apply_post_upload_lifecycle(
            kb_id="kb_bank",
            uploaded_docs=[uploaded_doc],
            md5_by_name={"anti_fraud_2024.pdf": expected_md5},
            compliance_meta=compliance_meta,
            doc_service=doc_svc,
            meta_service=meta_svc,
        )

        assert lifecycle["action"] == "CREATED"
        assert lifecycle["new_doc_id"] == "doc_v1"
        assert lifecycle["superseded_doc_ids"] == []
        assert doc_svc.docs["doc_v1"]["content_hash"] == expected_md5
        assert meta_svc.get_document_metadata("doc_v1") == {
            "content_md5": expected_md5,
            "reg_code": "BANK-ANTI-FRAUD-CTRL",
            "version": "v2024.1",
            "effective_date": "2024-01-01",
            "org_scope": "ALL",
            "doc_status": "active",
        }

    def test_scenario_2_identical_md5_is_skipped_without_reupload(self):
        doc_svc = _InMemoryDocumentService()
        raw_bytes = b"Exact same binary PDF payload"
        md5_hex = compute_md5_hex(raw_bytes)
        doc_svc.add_doc("doc_existing", "kb_bank", "original.pdf", content_hash=md5_hex, status="1")
        # Soft-deleted doc with another MD5 should NOT block upload.
        wasted_bytes = b"Previously deleted draft"
        doc_svc.add_doc("doc_wasted", "kb_bank", "wasted.pdf", content_hash=compute_md5_hex(wasted_bytes), status="0")

        dup_renamed = _FakeUploadFile("reuploaded_copy.pdf", raw_bytes)
        fresh_after_wasted = _FakeUploadFile("restored.pdf", wasted_bytes)
        in_batch_dup = _FakeUploadFile("restored_dup_in_same_req.pdf", wasted_bytes)

        new_entries, skipped = check_and_filter_duplicates(
            "kb_bank",
            [dup_renamed, fresh_after_wasted, in_batch_dup],
            doc_service=doc_svc,
        )

        assert len(new_entries) == 1
        assert new_entries[0][0].filename == "restored.pdf"
        assert new_entries[0][0].tell() == 0
        assert len(skipped) == 2
        assert skipped[0]["action"] == "SKIPPED_DUPLICATE"
        assert skipped[0]["existing_doc_id"] == "doc_existing"
        assert skipped[0]["content_md5"] == md5_hex
        assert skipped[1]["action"] == "SKIPPED_DUPLICATE"
        assert skipped[1]["existing_doc_name"] == "restored.pdf"

        # Same content uploaded into a DIFFERENT dataset must be allowed.
        other_kb_new, other_kb_skipped = check_and_filter_duplicates(
            "kb_other_branch",
            [_FakeUploadFile("original.pdf", raw_bytes)],
            doc_service=doc_svc,
        )
        assert len(other_kb_new) == 1
        assert other_kb_skipped == []

    def test_scenario_3_same_reg_code_supersedes_active_old_version_without_deleting(self):
        doc_svc = _InMemoryDocumentService()
        meta_svc = _InMemoryMetadataService(doc_svc)

        # Existing historical deprecated doc (must remain deprecated, untouched)
        doc_svc.add_doc("doc_2022", "kb_bank", "anti_fraud_2022.pdf", content_hash=compute_md5_hex(b"v2022"))
        meta_svc.update_document_metadata(
            "doc_2022",
            {
                "content_md5": compute_md5_hex(b"v2022"),
                "reg_code": "BANK-ANTI-FRAUD-CTRL",
                "version": "v2022.1",
                "effective_date": "2022-01-01",
                "doc_status": "deprecated",
                "org_scope": "ALL",
            },
        )

        # Existing currently active doc to be superseded
        doc_svc.add_doc("doc_2024", "kb_bank", "policy.pdf", content_hash=compute_md5_hex(b"v2024"))
        meta_svc.update_document_metadata(
            "doc_2024",
            {
                "content_md5": compute_md5_hex(b"v2024"),
                "reg_code": "BANK-ANTI-FRAUD-CTRL",
                "version": "v2024.1",
                "effective_date": "2024-01-01",
                "doc_status": "active",
                "org_scope": "ALL",
            },
        )

        # Unrelated active regulation (must stay active)
        doc_svc.add_doc("doc_other_reg", "kb_bank", "fee_2026.pdf", content_hash=compute_md5_hex(b"fee"))
        meta_svc.update_document_metadata(
            "doc_other_reg",
            {
                "content_md5": compute_md5_hex(b"fee"),
                "reg_code": "BANK-FEE-SCHEDULE",
                "version": "v2026.1",
                "effective_date": "2026-01-01",
                "doc_status": "active",
                "org_scope": "ALL",
            },
        )

        # Upload revised v2026 with SAME original filename -> FileService renamed it to policy(1).pdf
        v2026_md5 = compute_md5_hex(b"v2026 revised regulation text")
        uploaded_v2026 = doc_svc.add_doc("doc_2026", "kb_bank", "policy(1).pdf", content_hash="xxhash")
        lifecycle = apply_post_upload_lifecycle(
            kb_id="kb_bank",
            uploaded_docs=[uploaded_v2026],
            md5_by_name={"policy.pdf": v2026_md5},
            compliance_meta={
                "reg_code": "BANK-ANTI-FRAUD-CTRL",
                "version": "v2026.1",
                "effective_date": "2026-01-01",
                "org_scope": "ALL",
                "doc_status": "active",
            },
            doc_service=doc_svc,
            meta_service=meta_svc,
        )

        assert lifecycle["action"] == "SUPERSEDED"
        assert lifecycle["new_doc_id"] == "doc_2026"
        assert lifecycle["superseded_doc_ids"] == ["doc_2024"]
        assert doc_svc.deleted_ids == []  # Never physically deleted!
        assert "doc_2024" in doc_svc.docs
        assert doc_svc.docs["doc_2026"]["content_hash"] == v2026_md5

        old_meta = meta_svc.get_document_metadata("doc_2024")
        assert old_meta["doc_status"] == "superseded"
        assert old_meta["superseded_by"] == "doc_2026"
        assert old_meta["version"] == "v2024.1"

        assert meta_svc.get_document_metadata("doc_2026")["doc_status"] == "active"
        assert meta_svc.get_document_metadata("doc_2026")["content_md5"] == v2026_md5
        assert meta_svc.get_document_metadata("doc_2022")["doc_status"] == "deprecated"
        assert "superseded_by" not in meta_svc.get_document_metadata("doc_2022")
        assert meta_svc.get_document_metadata("doc_other_reg")["doc_status"] == "active"

    def test_scenario_4_manual_deprecate_marks_metadata_without_deleting(self):
        doc_svc = _InMemoryDocumentService()
        meta_svc = _InMemoryMetadataService(doc_svc)

        md5_hex = compute_md5_hex(b"Legacy branch notice")
        doc_svc.add_doc("doc_legacy", "kb_bank", "legacy_notice.pdf", content_hash=md5_hex)
        meta_svc.update_document_metadata(
            "doc_legacy",
            {
                "content_md5": md5_hex,
                "reg_code": "BANK-CASH-2023",
                "version": "v2023.2",
                "effective_date": "2023-06-01",
                "doc_status": "active",
                "org_scope": "ORG_SH_001",
            },
        )

        result = deprecate_document(
            dataset_id="kb_bank",
            document_id="doc_legacy",
            operator_id="compliance_officer_01",
            reason="监管新规已废止该通知",
            doc_service=doc_svc,
            meta_service=meta_svc,
        )

        assert result["action"] == "DEPRECATED"
        assert result["previous_status"] == "active"
        assert result["doc_status"] == "deprecated"
        assert result["deprecated_by"] == "compliance_officer_01"
        assert result["deprecate_reason"] == "监管新规已废止该通知"
        assert result["deprecated_at"].endswith("Z")
        assert doc_svc.deleted_ids == []
        assert "doc_legacy" in doc_svc.docs

        saved = meta_svc.get_document_metadata("doc_legacy")
        assert saved["doc_status"] == "deprecated"
        assert saved["deprecated_by"] == "compliance_officer_01"
        assert saved["deprecate_reason"] == "监管新规已废止该通知"
        assert saved["reg_code"] == "BANK-CASH-2023"
        assert saved["org_scope"] == "ORG_SH_001"

        with pytest.raises(LookupError):
            deprecate_document(
                dataset_id="kb_bank",
                document_id="nonexistent_doc",
                doc_service=doc_svc,
                meta_service=meta_svc,
            )


class TestDocumentApiHooksAndFeatureFlag:
    """Verify minimal feature-flagged hooks in api/apps/restful_apis/document_api.py."""

    def test_upload_hook_skips_duplicate_and_supersedes_when_enabled(self, monkeypatch):
        monkeypatch.setenv("FINANCE_COMPLIANCE_ENABLED", "1")
        doc_svc = _InMemoryDocumentService()
        meta_svc = _InMemoryMetadataService(doc_svc)
        upload_calls: list = []
        kb = SimpleNamespace(id="kb_bank", tenant_id="tenant_1")

        # 1) First upload
        v1_bytes = b"Regulation version 1 content"
        mod1 = _load_document_api(
            monkeypatch,
            doc_service=doc_svc,
            meta_service=meta_svc,
            upload_calls=upload_calls,
            form_data={"reg_code": "REG-001", "version": "v1", "effective_date": "2024-01-01"},
            file_objs=[_FakeUploadFile("reg.pdf", v1_bytes)],
        )
        res1 = asyncio.run(mod1._upload_local_documents(kb, "tenant_1"))
        assert res1["code"] == 0
        assert isinstance(res1["data"], list) and len(res1["data"]) == 1
        doc_v1_id = res1["data"][0]["id"]
        assert len(upload_calls) == 1
        assert doc_svc.docs[doc_v1_id]["content_hash"] == compute_md5_hex(v1_bytes)
        assert meta_svc.get_document_metadata(doc_v1_id)["doc_status"] == "active"

        # 2) Identical MD5 re-upload -> skipped before FileService.upload_document
        mod2 = _load_document_api(
            monkeypatch,
            doc_service=doc_svc,
            meta_service=meta_svc,
            upload_calls=upload_calls,
            form_data={"reg_code": "REG-001", "version": "v1"},
            file_objs=[_FakeUploadFile("reg_duplicate.pdf", v1_bytes)],
        )
        res2 = asyncio.run(mod2._upload_local_documents(kb, "tenant_1"))
        assert res2["code"] == 0
        assert res2["data"]["action"] == "SKIPPED_DUPLICATE"
        assert res2["data"]["documents"] == []
        assert len(res2["data"]["skipped_duplicates"]) == 1
        assert res2["data"]["skipped_duplicates"][0]["existing_doc_id"] == doc_v1_id
        assert len(upload_calls) == 1  # Upload was NOT called!

        # 3) Revised content with same reg_code -> uploads & supersedes doc_v1
        v2_bytes = b"Regulation version 2 revised content"
        mod3 = _load_document_api(
            monkeypatch,
            doc_service=doc_svc,
            meta_service=meta_svc,
            upload_calls=upload_calls,
            form_data={"reg_code": "REG-001", "version": "v2", "effective_date": "2026-01-01"},
            file_objs=[_FakeUploadFile("reg.pdf", v2_bytes)],
        )
        res3 = asyncio.run(mod3._upload_local_documents(kb, "tenant_1"))
        assert res3["code"] == 0
        assert isinstance(res3["data"], list) and len(res3["data"]) == 1
        doc_v2_id = res3["data"][0]["id"]
        assert len(upload_calls) == 2
        assert res3["data"][0]["compliance_lifecycle"] == {
            "action": "SUPERSEDED",
            "superseded_doc_ids": [doc_v1_id],
        }
        assert meta_svc.get_document_metadata(doc_v1_id)["doc_status"] == "superseded"
        assert meta_svc.get_document_metadata(doc_v1_id)["superseded_by"] == doc_v2_id
        assert meta_svc.get_document_metadata(doc_v2_id)["doc_status"] == "active"

    def test_upload_hook_bypasses_all_compliance_logic_when_flag_disabled(self, monkeypatch):
        monkeypatch.setenv("FINANCE_COMPLIANCE_ENABLED", "0")
        doc_svc = _InMemoryDocumentService()
        meta_svc = _InMemoryMetadataService(doc_svc)
        upload_calls: list = []
        kb = SimpleNamespace(id="kb_bank", tenant_id="tenant_1")

        same_bytes = b"Identical bytes allowed when feature flag is off"
        doc_svc.add_doc("doc_preexisting", "kb_bank", "existing.pdf", content_hash=compute_md5_hex(same_bytes))

        mod = _load_document_api(
            monkeypatch,
            doc_service=doc_svc,
            meta_service=meta_svc,
            upload_calls=upload_calls,
            form_data={"reg_code": "REG-BYPASS"},
            file_objs=[_FakeUploadFile("copy.pdf", same_bytes)],
        )
        res = asyncio.run(mod._upload_local_documents(kb, "tenant_1"))

        assert res["code"] == 0
        assert isinstance(res["data"], list) and len(res["data"]) == 1
        assert len(upload_calls) == 1  # Native upload executed without MD5 skip
        assert meta_svc.update_calls == []  # Lifecycle metadata hook skipped
        assert "compliance_lifecycle" not in res["data"][0]

    def test_deprecate_route_permissions_flag_and_success(self, monkeypatch):
        doc_svc = _InMemoryDocumentService()
        meta_svc = _InMemoryMetadataService(doc_svc)
        doc_svc.add_doc("doc_target", "kb_bank", "old_policy.pdf", content_hash=compute_md5_hex(b"old"))
        meta_svc.update_document_metadata("doc_target", {"reg_code": "REG-OLD", "doc_status": "active"})

        # Feature flag disabled -> rejected cleanly
        monkeypatch.setenv("FINANCE_COMPLIANCE_ENABLED", "0")
        mod_off = _load_document_api(
            monkeypatch,
            doc_service=doc_svc,
            meta_service=meta_svc,
            upload_calls=[],
            accessible=True,
            json_body={"reason": "test"},
        )
        res_off = asyncio.run(mod_off.deprecate_document_route("kb_bank", "doc_target", tenant_id="tenant_1"))
        assert res_off["code"] != 0

        # Unauthorized caller -> authentication error
        monkeypatch.setenv("FINANCE_COMPLIANCE_ENABLED", "1")
        mod_unauth = _load_document_api(
            monkeypatch,
            doc_service=doc_svc,
            meta_service=meta_svc,
            upload_calls=[],
            accessible=False,
            json_body={"reason": "unauth"},
        )
        res_unauth = asyncio.run(mod_unauth.deprecate_document_route("kb_bank", "doc_target", tenant_id="intruder"))
        assert res_unauth["code"] == 109

        # Authorized caller -> deprecates successfully
        mod_ok = _load_document_api(
            monkeypatch,
            doc_service=doc_svc,
            meta_service=meta_svc,
            upload_calls=[],
            accessible=True,
            json_body={"reason": "已废止，执行2026新口径"},
        )
        assert ("/datasets/<dataset_id>/documents/<document_id>/deprecate", ("POST",)) in mod_ok.manager.routes
        res_ok = asyncio.run(mod_ok.deprecate_document_route("kb_bank", "doc_target", tenant_id="officer_1"))
        assert res_ok["code"] == 0
        assert res_ok["data"]["action"] == "DEPRECATED"
        assert res_ok["data"]["doc_status"] == "deprecated"
        assert res_ok["data"]["deprecated_by"] == "officer_1"
        assert res_ok["data"]["deprecate_reason"] == "已废止，执行2026新口径"
        assert meta_svc.get_document_metadata("doc_target")["doc_status"] == "deprecated"
