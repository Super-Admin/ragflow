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
from pathlib import Path
import sys
import types

try:
    import json_repair  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover - isolated pytest runner without .venv deps
    sys.modules["json_repair"] = types.ModuleType("json_repair")

from common.metadata_utils import convert_conditions, meta_filter
import custom_finance.config as finance_config
from custom_finance.conflict_arbiter import (
    EMPTY_BLOCKED_DOC_ID,
    LATEST_VERSION_RECENCY_BONUS,
    STATUS_WEIGHT_MAP,
    arbitrate_chunks,
    fetch_doc_meta_map_for_chunks,
    is_finance_compliance_enabled,
    is_historical_query,
    parse_bool_flag,
    resolve_enforced_doc_ids,
)


def _sample_bank_metas() -> dict:
    return {
        "org_scope": {
            "ALL": ["doc_all_active", "doc_all_superseded", "doc_all_deprecated"],
            "ORG_SH_001": ["doc_sh_active", "doc_sh_superseded"],
            "ORG_HZ_002": ["doc_hz_active"],
        },
        "doc_status": {
            "active": ["doc_all_active", "doc_sh_active", "doc_hz_active"],
            "superseded": ["doc_all_superseded", "doc_sh_superseded"],
            "deprecated": ["doc_all_deprecated"],
        },
        "category": {
            "cash": ["doc_all_active", "doc_hz_active"],
            "wealth": ["doc_sh_active"],
        },
    }


class TestHistoricalQueryDetection:
    def test_explicit_flag_and_chinese_keywords(self):
        assert is_historical_query("现行大额现金管理阈值是多少？", include_historical=False) is False
        assert is_historical_query("现行大额现金管理阈值是多少？", include_historical=True) is True
        assert is_historical_query("请对比2024旧版与2026新版反诈制度差异") is True
        assert is_historical_query("修订前原规定对柜面复核是如何要求的？") is True
        assert is_historical_query("哪些历史废止条款不再适用？") is True
        assert is_historical_query("", include_historical=False) is False

    def test_parse_bool_flag(self):
        assert parse_bool_flag(True, False) is True
        assert parse_bool_flag(False, True) is False
        assert parse_bool_flag("true", False) is True
        assert parse_bool_flag("false", True) is False
        assert parse_bool_flag("0", True) is False
        assert parse_bool_flag(None, True) is True


class TestResolveEnforcedDocIdsSecurityAndRbac:
    def test_document_ids_cannot_bypass_metadata_condition(self):
        metas = _sample_bank_metas()
        metadata_condition = {
            "logic": "and",
            "conditions": [
                {"name": "org_scope", "comparison_operator": "in", "value": ["ALL", "ORG_SH_001"]},
            ],
        }

        # Attacker passes a Hangzhou branch doc_id explicitly hoping to bypass metadata_condition
        resolved, blocked = resolve_enforced_doc_ids(
            kb_ids=["kb_bank"],
            requested_doc_ids=["doc_hz_active"],
            metadata_condition=metadata_condition,
            question="大额现金复核限额",
            metas_provider=lambda _kbs: metas,
            meta_filter_fn=meta_filter,
            convert_conditions_fn=convert_conditions,
        )
        assert blocked is True
        assert resolved == [EMPTY_BLOCKED_DOC_ID]

        # Passing both an allowed doc and an unauthorized doc strictly intersects to the allowed subset
        resolved_mix, blocked_mix = resolve_enforced_doc_ids(
            kb_ids=["kb_bank"],
            requested_doc_ids=["doc_hz_active", "doc_sh_active", "doc_all_active"],
            metadata_condition=metadata_condition,
            question="大额现金复核限额",
            metas_provider=lambda _kbs: metas,
            meta_filter_fn=meta_filter,
            convert_conditions_fn=convert_conditions,
        )
        assert blocked_mix is False
        assert resolved_mix == ["doc_sh_active", "doc_all_active"]

    def test_caller_org_id_enforced_strict_intersection_even_with_or_condition(self):
        metas = _sample_bank_metas()
        # Caller supplies an OR condition matching Hangzhou cash doc, but caller belongs to Shanghai
        or_condition = {
            "logic": "or",
            "conditions": [
                {"name": "category", "comparison_operator": "is", "value": "cash"},
            ],
        }

        resolved, blocked = resolve_enforced_doc_ids(
            kb_ids=["kb_bank"],
            requested_doc_ids=["doc_hz_active", "doc_all_active"],
            metadata_condition=or_condition,
            caller_org_id="ORG_SH_001",
            question="大额现金阈值",
            metas_provider=lambda _kbs: metas,
            meta_filter_fn=meta_filter,
            convert_conditions_fn=convert_conditions,
        )
        assert blocked is False
        assert resolved == ["doc_all_active"]

        # Requesting ONLY Hangzhou doc with Shanghai caller_org_id is blocked
        resolved_denied, blocked_denied = resolve_enforced_doc_ids(
            kb_ids=["kb_bank"],
            requested_doc_ids=["doc_hz_active"],
            metadata_condition=None,
            caller_org_id="ORG_SH_001",
            question="杭州分行内部通知",
            metas_provider=lambda _kbs: metas,
            meta_filter_fn=meta_filter,
            convert_conditions_fn=convert_conditions,
        )
        assert blocked_denied is True
        assert resolved_denied == [EMPTY_BLOCKED_DOC_ID]

    def test_and_metadata_condition_with_empty_first_clause_blocks(self):
        metas = _sample_bank_metas()
        # Protects against upstream meta_filter skipping an empty first AND clause
        metadata_condition = {
            "logic": "and",
            "conditions": [
                {"name": "org_scope", "comparison_operator": "is", "value": "ORG_NON_EXISTENT"},
                {"name": "doc_status", "comparison_operator": "is", "value": "active"},
            ],
        }
        resolved, blocked = resolve_enforced_doc_ids(
            kb_ids=["kb_bank"],
            requested_doc_ids=None,
            metadata_condition=metadata_condition,
            question="合规管理规定",
            metas_provider=lambda _kbs: metas,
            meta_filter_fn=meta_filter,
            convert_conditions_fn=convert_conditions,
        )
        assert blocked is True
        assert resolved == [EMPTY_BLOCKED_DOC_ID]

    def test_default_mode_excludes_deprecated_and_superseded_docs(self):
        metas = _sample_bank_metas()

        resolved, blocked = resolve_enforced_doc_ids(
            kb_ids=["kb_bank"],
            requested_doc_ids=None,
            metadata_condition=None,
            caller_org_id="ORG_SH_001",
            include_historical=False,
            question="个人大额现金存取需要什么审批？",
            metas_provider=lambda _kbs: metas,
            meta_filter_fn=meta_filter,
            convert_conditions_fn=convert_conditions,
        )
        assert blocked is False
        assert set(resolved) == {"doc_all_active", "doc_sh_active"}

        # Explicitly asking for a deprecated doc in default mode is blocked
        resolved_dep, blocked_dep = resolve_enforced_doc_ids(
            kb_ids=["kb_bank"],
            requested_doc_ids=["doc_all_deprecated", "doc_all_superseded"],
            metadata_condition=None,
            include_historical=False,
            question="大额现金审批标准",
            metas_provider=lambda _kbs: metas,
            meta_filter_fn=meta_filter,
            convert_conditions_fn=convert_conditions,
        )
        assert blocked_dep is True
        assert resolved_dep == [EMPTY_BLOCKED_DOC_ID]

    def test_all_deprecated_kb_blocks_in_default_mode(self):
        metas = {
            "doc_status": {
                "deprecated": ["doc_old_1"],
                "superseded": ["doc_old_2"],
            }
        }
        resolved, blocked = resolve_enforced_doc_ids(
            kb_ids=["kb_bank"],
            requested_doc_ids=None,
            metadata_condition=None,
            include_historical=False,
            question="当前规定",
            metas_provider=lambda _kbs: metas,
            meta_filter_fn=meta_filter,
            convert_conditions_fn=convert_conditions,
        )
        assert blocked is True
        assert resolved == [EMPTY_BLOCKED_DOC_ID]

    def test_historical_mode_includes_old_versions_while_keeping_rbac(self):
        metas = _sample_bank_metas()
        resolved, blocked = resolve_enforced_doc_ids(
            kb_ids=["kb_bank"],
            requested_doc_ids=None,
            metadata_condition=None,
            caller_org_id="ORG_SH_001",
            include_historical=False,
            question="对比旧版与现行大额现金规定",
            metas_provider=lambda _kbs: metas,
            meta_filter_fn=meta_filter,
            convert_conditions_fn=convert_conditions,
        )
        assert blocked is False
        assert set(resolved) == {
            "doc_all_active",
            "doc_all_superseded",
            "doc_all_deprecated",
            "doc_sh_active",
            "doc_sh_superseded",
        }
        assert "doc_hz_active" not in resolved

    def test_legacy_unannotated_kb_passes_through_safely(self):
        # Empty metadata or metadata without doc_status should not break legacy KBs
        resolved_empty, blocked_empty = resolve_enforced_doc_ids(
            kb_ids=["kb_legacy"],
            requested_doc_ids=None,
            metadata_condition=None,
            question="普通查询",
            metas_provider=lambda _kbs: {},
            meta_filter_fn=meta_filter,
            convert_conditions_fn=convert_conditions,
        )
        assert blocked_empty is False
        assert resolved_empty is None

        resolved_req, blocked_req = resolve_enforced_doc_ids(
            kb_ids=["kb_legacy"],
            requested_doc_ids=["legacy_1", "legacy_2"],
            metadata_condition=None,
            question="普通查询",
            metas_provider=lambda _kbs: {"author": {"alice": ["legacy_1"]}},
            meta_filter_fn=meta_filter,
            convert_conditions_fn=convert_conditions,
        )
        assert blocked_req is False
        assert resolved_req == ["legacy_1", "legacy_2"]

    def test_metas_provider_error_fails_closed_when_rbac_active(self):
        def _boom(_kbs):
            raise RuntimeError("metadata backend unavailable")

        resolved, blocked = resolve_enforced_doc_ids(
            kb_ids=["kb_bank"],
            requested_doc_ids=["doc_sh_active"],
            metadata_condition=None,
            caller_org_id="ORG_SH_001",
            question="合规查询",
            metas_provider=_boom,
            meta_filter_fn=meta_filter,
            convert_conditions_fn=convert_conditions,
        )
        assert blocked is True
        assert resolved == [EMPTY_BLOCKED_DOC_ID]


class TestArbitrateChunks:
    def test_default_mode_filters_out_deprecated_and_superseded_defense_in_depth(self):
        chunks = [
            {"chunk_id": "c_active", "doc_id": "d_new", "similarity": 0.80, "content_with_weight": "单笔现金5万元以上需登记。"},
            {"chunk_id": "c_sup", "doc_id": "d_old", "similarity": 0.92, "content_with_weight": "单笔现金10万元以上需登记。"},
            {"chunk_id": "c_dep", "doc_id": "d_dep", "similarity": 0.95, "content_with_weight": "已废止旧口径。"},
        ]
        doc_meta_map = {
            "d_new": {
                "reg_code": "BANK-CASH-001",
                "version": "v2026.1",
                "effective_date": "2026-01-01",
                "doc_status": "active",
                "org_scope": "ALL",
            },
            "d_old": {
                "reg_code": "BANK-CASH-001",
                "version": "v2024.1",
                "effective_date": "2024-01-01",
                "doc_status": "superseded",
                "superseded_by": "d_new",
                "org_scope": "ALL",
            },
            "d_dep": {
                "reg_code": "BANK-OLD-002",
                "version": "v2021.0",
                "effective_date": "2021-06-01",
                "doc_status": "deprecated",
                "org_scope": "ALL",
            },
        }

        result = arbitrate_chunks(chunks, question="单笔大额现金登记门槛是多少？", doc_meta_map=doc_meta_map, include_historical=False)
        assert [c["chunk_id"] for c in result] == ["c_active"]
        assert result[0]["content_with_weight"] == "[现行有效 | 生效日: 2026-01-01 | 版本: v2026.1] 单笔现金5万元以上需登记。"
        cm = result[0]["compliance_meta"]
        assert cm["reg_code"] == "BANK-CASH-001"
        assert cm["version"] == "v2026.1"
        assert cm["effective_date"] == "2026-01-01"
        assert cm["doc_status"] == "active"
        assert cm["superseded_by"] == ""
        assert cm["org_scope"] == "ALL"
        # Single surviving doc in reg_code family -> no conflict bonus
        assert cm["arbitrated_score"] == 0.8
        assert cm["original_similarity"] == 0.8

    def test_historical_comparison_boosts_newer_version_and_injects_banners_idempotently(self):
        chunks = [
            {"chunk_id": "c_old_sup", "doc_id": "d_2024", "similarity": 0.88, "content_with_weight": "2024版旧规：大额现金复核线10万元。"},
            {"chunk_id": "c_new_act", "doc_id": "d_2026", "similarity": 0.85, "content_with_weight": "2026版新规：大额现金复核线5万元。"},
            {"chunk_id": "c_old_dep", "doc_id": "d_2022", "similarity": 0.90, "content_with_weight": "2022版废止通知：20万元复核。"},
        ]
        doc_meta_map = {
            "d_2024": {
                "reg_code": "BANK-CASH-001",
                "version": "v2024.1",
                "effective_date": "2024-01-01",
                "doc_status": "superseded",
                "superseded_by": "d_2026",
                "org_scope": "ALL",
            },
            "d_2026": {
                "reg_code": "BANK-CASH-001",
                "version": "v2026.1",
                "effective_date": "2026-01-01",
                "doc_status": "active",
                "org_scope": "ALL",
            },
            "d_2022": {
                "reg_code": "BANK-CASH-001",
                "version": "v2022.0",
                "effective_date": "2022-01-01",
                "doc_status": "deprecated",
                "org_scope": "ALL",
            },
        }

        result = arbitrate_chunks(chunks, question="请对比旧版和新版大额现金复核线规定", doc_meta_map=doc_meta_map, include_historical=False)
        assert [c["chunk_id"] for c in result] == ["c_new_act", "c_old_sup", "c_old_dep"]

        # Verify exact score arithmetic
        assert result[0]["compliance_meta"]["arbitrated_score"] == 0.93  # 0.85 * 1.0 + 0.08
        assert result[1]["compliance_meta"]["arbitrated_score"] == 0.572  # 0.88 * 0.65 + 0.0
        assert result[2]["compliance_meta"]["arbitrated_score"] == 0.45  # 0.90 * 0.50 + 0.0

        # Verify exact compliance banners
        assert result[0]["content_with_weight"].startswith("[现行有效 | 生效日: 2026-01-01 | 版本: v2026.1] ")
        assert result[1]["content_with_weight"].startswith("[已替代旧规 | 已被 d_2026 替代 | 仅作历史对照] ")
        assert result[2]["content_with_weight"].startswith("[已废止旧规 | 仅作历史对照] ")

        # Idempotency: re-running arbitrate_chunks must NOT duplicate banners or double-score
        result_second = arbitrate_chunks(result, question="请对比旧版和新版大额现金复核线规定", doc_meta_map=doc_meta_map, include_historical=False)
        assert [c["chunk_id"] for c in result_second] == ["c_new_act", "c_old_sup", "c_old_dep"]
        for first, second in zip(result, result_second):
            assert first["content_with_weight"] == second["content_with_weight"]
            assert first["compliance_meta"] == second["compliance_meta"]
        assert result_second[0]["content_with_weight"].count("[现行有效 |") == 1
        assert result_second[1]["content_with_weight"].count("[已替代旧规 |") == 1
        assert result_second[2]["content_with_weight"].count("[已废止旧规 |") == 1

    def test_newer_active_beats_slightly_higher_scoring_older_active_in_same_reg_code(self):
        chunks = [
            {"chunk_id": "c_2024", "doc_id": "d_2024", "similarity": 0.88, "content_with_weight": "2024条款"},
            {"chunk_id": "c_2026", "doc_id": "d_2026", "similarity": 0.85, "content_with_weight": "2026条款"},
        ]
        doc_meta_map = {
            "d_2024": {"reg_code": "BANK-ANTI-FRAUD", "version": "v2024.1", "effective_date": "2024-03-01", "doc_status": "active", "org_scope": "ALL"},
            "d_2026": {"reg_code": "BANK-ANTI-FRAUD", "version": "v2026.1", "effective_date": "2026-01-15", "doc_status": "active", "org_scope": "ALL"},
        }
        result = arbitrate_chunks(chunks, question="反诈管控要求", doc_meta_map=doc_meta_map)
        assert [c["chunk_id"] for c in result] == ["c_2026", "c_2024"]
        assert result[0]["compliance_meta"]["arbitrated_score"] == 0.93
        assert result[1]["compliance_meta"]["arbitrated_score"] == 0.88

    def test_score_capped_at_one(self):
        chunks = [
            {"chunk_id": "c_old", "doc_id": "d_old", "similarity": 0.70, "content_with_weight": "old"},
            {"chunk_id": "c_new", "doc_id": "d_new", "similarity": 0.97, "content_with_weight": "new"},
        ]
        doc_meta_map = {
            "d_old": {"reg_code": "BANK-CAP", "version": "v1", "effective_date": "2024-01-01", "doc_status": "superseded", "superseded_by": "d_new"},
            "d_new": {"reg_code": "BANK-CAP", "version": "v2", "effective_date": "2026-01-01", "doc_status": "active"},
        }
        result = arbitrate_chunks(chunks, question="对比历史版本", doc_meta_map=doc_meta_map, include_historical=True)
        assert result[0]["chunk_id"] == "c_new"
        assert result[0]["compliance_meta"]["arbitrated_score"] == 1.0

    def test_non_annotated_legacy_docs_pass_through_safely(self):
        chunks = [
            {"chunk_id": "legacy_low", "doc_id": "doc_legacy_1", "similarity": 0.60, "content_with_weight": "历史无标签普通文档A"},
            {"chunk_id": "legacy_high", "doc_id": "doc_legacy_2", "similarity": 0.82, "content_with_weight": "历史无标签普通文档B"},
            {"chunk_id": "legacy_no_doc", "similarity": 0.50, "content_with_weight": "无doc_id片段"},
        ]
        result = arbitrate_chunks(chunks, question="普通业务咨询", doc_meta_map={})
        assert [c["chunk_id"] for c in result] == ["legacy_high", "legacy_low", "legacy_no_doc"]
        # Unannotated legacy docs should NOT get misleading compliance banners
        assert result[0]["content_with_weight"] == "历史无标签普通文档B"
        assert result[1]["content_with_weight"] == "历史无标签普通文档A"
        assert result[2]["content_with_weight"] == "无doc_id片段"
        for item in result:
            cm = item["compliance_meta"]
            assert cm["doc_status"] == ""
            assert cm["reg_code"] == ""
            assert set(cm.keys()) == {
                "reg_code",
                "version",
                "effective_date",
                "doc_status",
                "superseded_by",
                "org_scope",
                "arbitrated_score",
                "original_similarity",
            }


class TestMetadataFetcherAndSearchCleanup:
    def test_fetch_doc_meta_map_for_chunks_batches_by_kb_and_handles_errors(self):
        calls = []

        def _fake_fetcher(doc_ids, kb_id):
            calls.append((kb_id, sorted(doc_ids)))
            if kb_id == "kb_bad":
                raise RuntimeError("es timeout")
            return {doc_id: {"doc_status": "active", "kb": kb_id} for doc_id in doc_ids}

        chunks = [
            {"doc_id": "d1", "kb_id": "kb_1"},
            {"doc_id": "d2", "kb_id": ["kb_1", "kb_bad"]},
            {"doc_id": "d3"},
        ]
        meta_map = fetch_doc_meta_map_for_chunks(chunks, kb_ids=["kb_fallback"], metadata_fetcher=_fake_fetcher)
        assert meta_map["d1"]["doc_status"] == "active"
        assert meta_map["d2"]["doc_status"] == "active"
        assert meta_map["d3"]["kb"] == "kb_fallback"
        assert len(calls) == 3

    def test_search_py_has_no_debug_rerank_print_statements(self):
        repo_root = Path(__file__).resolve().parents[3]
        search_py = (repo_root / "rag" / "nlp" / "search.py").read_text(encoding="utf-8")
        assert 'print(f"[DEBUG rerank_by_model]' not in search_py
        assert "print(" not in search_py.split("def rerank_by_model")[1].split("def hybrid_similarity")[0]

    def test_config_symbol_parity_and_key_mapping_preservation(self):
        assert is_finance_compliance_enabled is finance_config.is_finance_compliance_enabled
        assert STATUS_WEIGHT_MAP is finance_config.STATUS_WEIGHT_MAP
        assert LATEST_VERSION_RECENCY_BONUS == finance_config.LATEST_VERSION_RECENCY_BONUS

        # Mirror chunk_api.py key_mapping to ensure compliance_meta survives response mapping
        chunks = [
            {
                "chunk_id": "c1",
                "doc_id": "d1",
                "kb_id": "kb1",
                "similarity": 0.85,
                "content_with_weight": "现行条文内容",
            }
        ]
        arbitrated = arbitrate_chunks(
            chunks,
            question="合规要求",
            doc_meta_map={
                "d1": {
                    "reg_code": "REG-001",
                    "version": "v2026.1",
                    "effective_date": "2026-01-01",
                    "doc_status": "active",
                    "org_scope": "ALL",
                }
            },
        )
        key_mapping = {
            "chunk_id": "id",
            "content_with_weight": "content",
            "doc_id": "document_id",
            "important_kwd": "important_keywords",
            "question_kwd": "questions",
            "docnm_kwd": "document_keyword",
            "kb_id": "dataset_id",
        }
        mapped = [{key_mapping.get(k, k): v for k, v in ck.items()} for ck in arbitrated]
        assert mapped[0]["id"] == "c1"
        assert mapped[0]["document_id"] == "d1"
        assert mapped[0]["content"].startswith("[现行有效 | 生效日: 2026-01-01 | 版本: v2026.1] ")
        assert mapped[0]["compliance_meta"]["reg_code"] == "REG-001"
        assert mapped[0]["compliance_meta"]["arbitrated_score"] == 0.85
