"""Unit tests for custom_finance.compliance_mcp_server."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from starlette.testclient import TestClient

from custom_finance.compliance_mcp_server import (
    SERVICE_NAME,
    TOOL_NAME,
    build_compliance_metadata_condition,
    compute_hmac_signature,
    create_compliance_mcp_app,
    format_compliance_citations,
    verify_internal_headers,
)

TEST_SECRET = "unit-test-hmac-secret-zhishi-2026"


def _signed_headers(
    *,
    method: str = "POST",
    path: str = "/mcp",
    org_id: str = "ORG_SH_001",
    trace_id: str = "trace-2026-0001",
    ts: str | None = None,
    secret: str = TEST_SECRET,
) -> dict[str, str]:
    ts_str = ts if ts is not None else str(int(time.time()))
    sig = compute_hmac_signature(
        secret=secret,
        method=method,
        path=path,
        ts=ts_str,
        trace_id=trace_id,
        org_id=org_id,
    )
    return {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "X-Internal-Ts": ts_str,
        "X-Internal-Sig": sig,
        "X-Org-Id": org_id,
        "X-Trace-Id": trace_id,
    }


def _mcp_rpc_payload(method: str, params: dict[str, Any] | None = None, req_id: int = 1) -> dict[str, Any]:
    body: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": method,
    }
    if params is not None:
        body["params"] = params
    return body


def test_health_endpoint_accessible_without_auth() -> None:
    app = create_compliance_mcp_app(hmac_secret=TEST_SECRET, dataset_ids=["kb_bank_01"])
    with TestClient(app) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["service"] == SERVICE_NAME
    assert body["tool"] == TOOL_NAME
    assert "streamable-http:/mcp" in body["transports"]
    assert "sse:/sse" in body["transports"]


def test_hmac_verification_unit_cases() -> None:
    now = 1_750_000_000.0
    ts = str(int(now))
    sig = compute_hmac_signature(TEST_SECRET, "POST", "/mcp", ts, "tr-1", "ORG_SH_001")
    valid_headers = {
        "X-Internal-Ts": ts,
        "X-Internal-Sig": sig,
        "X-Org-Id": "ORG_SH_001",
        "X-Trace-Id": "tr-1",
    }

    ok, reason, identity = verify_internal_headers(valid_headers, "POST", "/mcp", TEST_SECRET, now=now)
    assert ok is True
    assert reason == "ok"
    assert identity["org_id"] == "ORG_SH_001"
    assert identity["trace_id"] == "tr-1"

    # Expired timestamp (> 60s skew)
    ok_exp, reason_exp, _ = verify_internal_headers(valid_headers, "POST", "/mcp", TEST_SECRET, now=now + 61)
    assert ok_exp is False
    assert "skew" in reason_exp.lower() or "expired" in reason_exp.lower()

    # Future timestamp (> 60s skew)
    ok_fut, _, _ = verify_internal_headers(valid_headers, "POST", "/mcp", TEST_SECRET, now=now - 61)
    assert ok_fut is False

    # Tampered org_id
    tampered = dict(valid_headers)
    tampered["X-Org-Id"] = "ORG_HZ_002"
    ok_tamper, reason_tamper, _ = verify_internal_headers(tampered, "POST", "/mcp", TEST_SECRET, now=now)
    assert ok_tamper is False
    assert "signature" in reason_tamper.lower()

    # Missing header
    missing = dict(valid_headers)
    del missing["X-Trace-Id"]
    ok_missing, reason_missing, _ = verify_internal_headers(missing, "POST", "/mcp", TEST_SECRET, now=now)
    assert ok_missing is False
    assert "missing" in reason_missing.lower()


def test_middleware_rejects_missing_expired_and_tampered_headers_with_401() -> None:
    app = create_compliance_mcp_app(hmac_secret=TEST_SECRET, dataset_ids=["kb_bank_01"])
    rpc_body = _mcp_rpc_payload("tools/list")

    with TestClient(app) as client:
        # 1. Missing all auth headers -> 401
        r_missing = client.post("/mcp", json=rpc_body)
        assert r_missing.status_code == 401
        assert r_missing.json()["error"] == "unauthorized"

        # 2. Missing a single required header (X-Org-Id) -> 401
        partial_headers = _signed_headers()
        del partial_headers["X-Org-Id"]
        r_partial = client.post("/mcp", json=rpc_body, headers=partial_headers)
        assert r_partial.status_code == 401

        # 3. Expired timestamp (120 seconds old) -> 401
        expired_headers = _signed_headers(ts=str(int(time.time()) - 120))
        r_expired = client.post("/mcp", json=rpc_body, headers=expired_headers)
        assert r_expired.status_code == 401

        # 4. Tampered org_id after signing -> 401
        tampered_headers = _signed_headers(org_id="ORG_SH_001")
        tampered_headers["X-Org-Id"] = "ORG_HZ_002"
        r_tampered = client.post("/mcp", json=rpc_body, headers=tampered_headers)
        assert r_tampered.status_code == 401

        # 5. Wrong secret -> 401
        wrong_secret_headers = _signed_headers(secret="wrong-secret")
        r_wrong = client.post("/mcp", json=rpc_body, headers=wrong_secret_headers)
        assert r_wrong.status_code == 401

        # 6. SSE endpoint also protected -> 401 without auth
        r_sse_unauth = client.get("/sse")
        assert r_sse_unauth.status_code == 401


def test_tools_list_exposes_single_tool_without_org_id_argument() -> None:
    app = create_compliance_mcp_app(hmac_secret=TEST_SECRET, dataset_ids=["kb_bank_01"])
    headers = _signed_headers(org_id="ORG_SH_001", trace_id="trace-list-001")

    with TestClient(app) as client:
        resp = client.post("/mcp", json=_mcp_rpc_payload("tools/list"), headers=headers)

    assert resp.status_code == 200
    payload = resp.json()
    tools = payload["result"]["tools"]
    assert len(tools) == 1
    tool = tools[0]
    assert tool["name"] == TOOL_NAME
    props = tool["inputSchema"]["properties"]
    assert set(props.keys()) == {"query", "include_historical", "top_k"}
    assert "org_id" not in props


def test_search_bank_compliance_enforces_org_scope_and_active_filter_and_emits_trace(caplog: Any) -> None:
    captured_calls: list[tuple[dict[str, Any], dict[str, str]]] = []

    async def fake_retrieval(payload: dict[str, Any], forward_headers: dict[str, str]) -> dict[str, Any]:
        captured_calls.append((payload, forward_headers))
        return {
            "code": 0,
            "data": {
                "total": 1,
                "chunks": [
                    {
                        "id": "chunk-1",
                        "document_keyword": "01_商业银行理财与大额现金业务合规管理办法.docx",
                        "content": "[现行有效 | 生效日: 2026-01-01 | 版本: v2026.1] 第十条 个人客户单日累计现金支取达到人民币20万元（含）以上的...",
                        "positions": [[2, 100, 200, 300, 400]],
                        "similarity": 0.91,
                        "compliance_meta": {
                            "reg_code": "BANK-CASH-2026",
                            "version": "v2026.1",
                            "doc_status": "active",
                            "effective_date": "2026-01-01",
                            "arbitrated_score": 0.99,
                        },
                    }
                ],
            },
        }

    app = create_compliance_mcp_app(
        hmac_secret=TEST_SECRET,
        dataset_ids=["kb_bank_compliance"],
        retrieval_fn=fake_retrieval,
    )
    headers = _signed_headers(org_id="ORG_SH_001", trace_id="trace-active-001")
    call_body = _mcp_rpc_payload(
        "tools/call",
        params={
            "name": TOOL_NAME,
            "arguments": {
                "query": "单日累计支取现金20万元以上如何审批报送？",
                "top_k": 5,
            },
        },
        req_id=2,
    )

    with caplog.at_level(logging.INFO, logger="zhishi.mcp.trace"):
        with TestClient(app) as client:
            resp = client.post("/mcp", json=call_body, headers=headers)

    assert resp.status_code == 200
    assert len(captured_calls) == 1
    sent_payload, sent_headers = captured_calls[0]

    assert sent_headers["X-Org-Id"] == "ORG_SH_001"
    assert sent_headers["X-Trace-Id"] == "trace-active-001"
    assert sent_payload["dataset_ids"] == ["kb_bank_compliance"]
    assert sent_payload["enable_conflict_arbitration"] is True
    assert sent_payload["include_historical"] is False
    assert sent_payload["caller_org_id"] == "ORG_SH_001"
    assert sent_payload["metadata_condition"] == {
        "logic": "and",
        "conditions": [
            {"name": "org_scope", "comparison_operator": "in", "value": ["ALL", "ORG_SH_001"]},
            {"name": "doc_status", "comparison_operator": "is", "value": "active"},
        ],
    }

    rpc_result = resp.json()["result"]
    assert rpc_result.get("isError") is not True
    tool_output = json.loads(rpc_result["content"][0]["text"])
    assert tool_output["org_id"] == "ORG_SH_001"
    assert tool_output["trace_id"] == "trace-active-001"
    assert tool_output["include_historical"] is False
    assert tool_output["total"] == 1

    citation = tool_output["citations"][0]
    assert citation == {
        "doc_name": "01_商业银行理财与大额现金业务合规管理办法.docx",
        "version": "v2026.1",
        "doc_status": "active",
        "effective_date": "2026-01-01",
        "page": 2,
        "arbitrated_score": 0.99,
        "content": "[现行有效 | 生效日: 2026-01-01 | 版本: v2026.1] 第十条 个人客户单日累计现金支取达到人民币20万元（含）以上的...",
    }

    # Verify structured JSON trace log emitted
    trace_entries = [json.loads(rec.message) for rec in caplog.records if rec.name == "zhishi.mcp.trace"]
    ok_traces = [entry for entry in trace_entries if entry.get("status") == "ok"]
    assert len(ok_traces) == 1
    assert ok_traces[0]["service_name"] == "zhishi-mcp"
    assert ok_traces[0]["trace_id"] == "trace-active-001"
    assert ok_traces[0]["org_id"] == "ORG_SH_001"
    assert isinstance(ok_traces[0]["latency_ms"], (int, float))


def test_historical_flag_toggle_removes_active_only_constraint_while_keeping_org_scope() -> None:
    captured_calls: list[dict[str, Any]] = []

    async def fake_retrieval(payload: dict[str, Any], _headers: dict[str, str]) -> dict[str, Any]:
        captured_calls.append(payload)
        return {
            "code": 0,
            "data": {
                "total": 2,
                "chunks": [
                    {
                        "document_keyword": "华商银规_2026版.docx",
                        "content": "[现行有效 | 生效日: 2026-01-01 | 版本: v2026.1] 新版条文",
                        "page": 1,
                        "compliance_meta": {
                            "version": "v2026.1",
                            "doc_status": "active",
                            "effective_date": "2026-01-01",
                            "arbitrated_score": 0.96,
                        },
                    },
                    {
                        "document_keyword": "华商银规_2023版.docx",
                        "content": "[已替代旧规 | 已被 doc_new 替代 | 仅作历史对照] 旧版条文",
                        "page": 3,
                        "compliance_meta": {
                            "version": "v2023.1",
                            "doc_status": "superseded",
                            "effective_date": "2023-03-01",
                            "arbitrated_score": 0.58,
                        },
                    },
                ],
            },
        }

    app = create_compliance_mcp_app(
        hmac_secret=TEST_SECRET,
        dataset_ids=["kb_bank_compliance"],
        retrieval_fn=fake_retrieval,
    )
    headers = _signed_headers(org_id="ORG_HZ_002", trace_id="trace-hist-002")
    call_body = _mcp_rpc_payload(
        "tools/call",
        params={
            "name": TOOL_NAME,
            "arguments": {
                "query": "对比2023旧版和2026新版大额现金支取审批要求",
                "include_historical": True,
                "top_k": 99,  # should be clamped to 10
            },
        },
        req_id=3,
    )

    with TestClient(app) as client:
        resp = client.post("/mcp", json=call_body, headers=headers)

    assert resp.status_code == 200
    assert len(captured_calls) == 1
    sent = captured_calls[0]

    assert sent["include_historical"] is True
    assert sent["enable_conflict_arbitration"] is True
    assert sent["page_size"] == 10  # clamped max
    assert sent["metadata_condition"] == {
        "logic": "and",
        "conditions": [
            {"name": "org_scope", "comparison_operator": "in", "value": ["ALL", "ORG_HZ_002"]},
        ],
    }

    tool_output = json.loads(resp.json()["result"]["content"][0]["text"])
    assert tool_output["include_historical"] is True
    assert [c["doc_status"] for c in tool_output["citations"]] == ["active", "superseded"]


def test_metadata_condition_and_citation_helper_edge_cases() -> None:
    cond_all = build_compliance_metadata_condition("ALL", include_historical=False)
    assert cond_all["conditions"][0]["value"] == ["ALL"]
    assert cond_all["conditions"][1] == {"name": "doc_status", "comparison_operator": "is", "value": "active"}

    formatted = format_compliance_citations(
        [
            {
                "docnm_kwd": "legacy.pdf",
                "content_with_weight": "条款正文",
                "page_num_int": [4],
                "similarity": 0.77,
            }
        ],
        top_k=5,
    )
    assert formatted[0]["doc_name"] == "legacy.pdf"
    assert formatted[0]["page"] == 4
    assert formatted[0]["arbitrated_score"] == 0.77
    assert formatted[0]["doc_status"] == "active"


def test_search_bank_compliance_clamps_low_top_k_and_logs_retrieval_error(caplog: Any) -> None:
    seen_page_sizes: list[int] = []

    async def failing_retrieval(payload: dict[str, Any], _headers: dict[str, str]) -> dict[str, Any]:
        seen_page_sizes.append(payload["page_size"])
        raise RuntimeError("RAGFlow retrieval timeout")

    app = create_compliance_mcp_app(
        hmac_secret=TEST_SECRET,
        dataset_ids=["kb_bank_compliance"],
        retrieval_fn=failing_retrieval,
    )
    headers = _signed_headers(org_id="ORG_SH_001", trace_id="trace-err-001")
    call_body = _mcp_rpc_payload(
        "tools/call",
        params={
            "name": TOOL_NAME,
            "arguments": {
                "query": "双录保存期限",
                "top_k": 0,  # should be clamped to 1
            },
        },
        req_id=4,
    )

    with caplog.at_level(logging.INFO, logger="zhishi.mcp.trace"):
        with TestClient(app) as client:
            resp = client.post("/mcp", json=call_body, headers=headers)

    assert resp.status_code == 200
    assert seen_page_sizes == [1]
    assert resp.json()["result"]["isError"] is True

    trace_entries = [json.loads(rec.message) for rec in caplog.records if rec.name == "zhishi.mcp.trace"]
    err_traces = [entry for entry in trace_entries if entry.get("status") == "error"]
    assert len(err_traces) == 1
    assert err_traces[0]["service_name"] == "zhishi-mcp"
    assert err_traces[0]["trace_id"] == "trace-err-001"
    assert err_traces[0]["org_id"] == "ORG_SH_001"


def test_direct_tool_call_without_verified_context_fails_closed() -> None:
    import asyncio

    import pytest

    app = create_compliance_mcp_app(hmac_secret=TEST_SECRET, dataset_ids=["kb_bank_compliance"])
    mcp_instance = app.state.mcp

    with pytest.raises(Exception, match="Missing server-verified X-Org-Id"):
        asyncio.run(mcp_instance.call_tool(TOOL_NAME, {"query": "越权直接调用"}))


def test_search_bank_compliance_raises_error_on_nonzero_ragflow_code(caplog: Any) -> None:
    async def error_code_retrieval(_payload: dict[str, Any], _headers: dict[str, str]) -> dict[str, Any]:
        return {
            "code": 102,
            "message": "`dataset_ids` is required.",
            "data": None,
        }

    app = create_compliance_mcp_app(
        hmac_secret=TEST_SECRET,
        dataset_ids=[],
        retrieval_fn=error_code_retrieval,
    )
    headers = _signed_headers(org_id="ORG_SH_001", trace_id="trace-code102-001")
    call_body = _mcp_rpc_payload(
        "tools/call",
        params={
            "name": TOOL_NAME,
            "arguments": {"query": "大额现金支取阈值"},
        },
        req_id=5,
    )

    with caplog.at_level(logging.INFO, logger="zhishi.mcp.trace"):
        with TestClient(app) as client:
            resp = client.post("/mcp", json=call_body, headers=headers)

    assert resp.status_code == 200
    rpc_result = resp.json()["result"]
    assert rpc_result["isError"] is True
    assert "code=102" in rpc_result["content"][0]["text"]

    trace_entries = [json.loads(rec.message) for rec in caplog.records if rec.name == "zhishi.mcp.trace"]
    err_traces = [entry for entry in trace_entries if entry.get("status") == "error"]
    assert len(err_traces) == 1
    assert err_traces[0]["service_name"] == "zhishi-mcp"
    assert err_traces[0]["trace_id"] == "trace-code102-001"
    assert err_traces[0]["org_id"] == "ORG_SH_001"
    assert "code=102" in err_traces[0]["error"]


