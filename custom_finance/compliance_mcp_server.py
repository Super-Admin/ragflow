"""Standardized Enterprise FastMCP Compliance Retrieval Server for Commercial Banking.

Exposes a single high-cohesion MCP tool (`search_bank_compliance`) over both
Streamable-HTTP (`/mcp`) and SSE (`/sse`, `/messages/`) transports, guarded by
strict server-side HMAC-SHA256 authentication middleware and server-enforced
RBAC (`org_scope`) + regulation lifecycle (`doc_status`) metadata filtering.

Default listening port: 9386 (configurable via ``MCP_PORT``).
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import hmac
import json
import logging
import math
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

try:
    from custom_finance.config import (
        DOC_STATUS_ACTIVE,
        HMAC_MAX_SKEW_SECONDS,
        INTERNAL_HMAC_SECRET,
        ORG_SCOPE_ALL,
    )
except ImportError:
    INTERNAL_HMAC_SECRET = os.getenv("FINANCE_INTERNAL_HMAC_SECRET", "dev-only-change-me-in-prod")
    HMAC_MAX_SKEW_SECONDS = 60
    DOC_STATUS_ACTIVE = "active"
    ORG_SCOPE_ALL = "ALL"

SERVICE_NAME = "zhishi-mcp"
TOOL_NAME = "search_bank_compliance"
DEFAULT_MCP_HOST = "0.0.0.0"
DEFAULT_MCP_PORT = 9386
DEFAULT_RAGFLOW_BASE_URL = "http://127.0.0.1:9380"
DEFAULT_TOP_K = 5
MIN_TOP_K = 1
MAX_TOP_K = 10

HEADER_TS = "x-internal-ts"
HEADER_SIG = "x-internal-sig"
HEADER_ORG_ID = "x-org-id"
HEADER_TRACE_ID = "x-trace-id"

PUBLIC_HEALTH_PATH = "/health"

logger = logging.getLogger(__name__)
trace_logger = logging.getLogger("zhishi.mcp.trace")

# Request-scoped verified identity propagated strictly by ASGI auth middleware.
_current_org_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("zhishi_mcp_org_id", default=None)
_current_trace_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("zhishi_mcp_trace_id", default=None)

RetrievalFn = Callable[[dict[str, Any], dict[str, str]], Awaitable[dict[str, Any]]]


def get_hmac_secret(override: str | None = None) -> str:
    """Resolve the active HMAC shared secret with explicit override precedence."""
    if override is not None:
        return override
    return os.getenv("FINANCE_INTERNAL_HMAC_SECRET", INTERNAL_HMAC_SECRET)


def compute_hmac_signature(
    secret: str,
    method: str,
    path: str,
    ts: str,
    trace_id: str,
    org_id: str,
) -> str:
    """Compute hex-encoded HMAC-SHA256(secret, method + path + ts + trace_id + org_id)."""
    canonical_payload = f"{method.upper()}{path}{ts}{trace_id}{org_id}"
    return hmac.new(
        secret.encode("utf-8"),
        canonical_payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_internal_headers(
    headers: Mapping[str, str],
    method: str,
    path: str,
    secret: str,
    max_skew_seconds: int = HMAC_MAX_SKEW_SECONDS,
    now: float | None = None,
) -> tuple[bool, str, dict[str, str]]:
    """Validate internal gateway HMAC headers and replay window.

    Required headers (case-insensitive):
    - ``X-Internal-Ts``: Unix epoch seconds within ``max_skew_seconds`` (default 60s).
    - ``X-Internal-Sig``: ``HMAC-SHA256(secret, method + path + ts + trace_id + org_id)``.
    - ``X-Org-Id``: Authenticated caller organization / branch identifier.
    - ``X-Trace-Id``: Distributed trace identifier.
    """
    lowered = {k.lower(): (v.strip() if isinstance(v, str) else str(v).strip()) for k, v in headers.items()}

    missing = [
        hdr
        for hdr in (HEADER_TS, HEADER_SIG, HEADER_ORG_ID, HEADER_TRACE_ID)
        if not lowered.get(hdr)
    ]
    if missing:
        return False, f"Missing required internal auth header(s): {', '.join(missing)}", {}

    ts_raw = lowered[HEADER_TS]
    sig_raw = lowered[HEADER_SIG]
    org_id = lowered[HEADER_ORG_ID]
    trace_id = lowered[HEADER_TRACE_ID]

    try:
        ts_val = float(ts_raw)
    except ValueError:
        return False, "Invalid X-Internal-Ts timestamp format", {"org_id": org_id, "trace_id": trace_id}

    if not math.isfinite(ts_val):
        return False, "Non-finite X-Internal-Ts timestamp", {"org_id": org_id, "trace_id": trace_id}

    current_ts = time.time() if now is None else now
    if abs(current_ts - ts_val) > max_skew_seconds:
        return (
            False,
            f"Expired or skewed X-Internal-Ts timestamp (max skew {max_skew_seconds}s)",
            {"org_id": org_id, "trace_id": trace_id},
        )

    expected_sig = compute_hmac_signature(
        secret=secret,
        method=method,
        path=path,
        ts=ts_raw,
        trace_id=trace_id,
        org_id=org_id,
    )
    if not hmac.compare_digest(expected_sig, sig_raw.lower()):
        return False, "Invalid X-Internal-Sig signature", {"org_id": org_id, "trace_id": trace_id}

    return True, "ok", {"org_id": org_id, "trace_id": trace_id, "ts": ts_raw}


def emit_trace_log(
    *,
    trace_id: str,
    org_id: str,
    latency_ms: float,
    status: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit a structured single-line JSON trace log for observability and audit."""
    record: dict[str, Any] = {
        "service_name": SERVICE_NAME,
        "trace_id": trace_id or "unknown",
        "org_id": org_id or "unknown",
        "latency_ms": round(float(latency_ms), 2),
        "status": status,
    }
    if extra:
        record.update(extra)
    trace_logger.info(json.dumps(record, ensure_ascii=False))
    return record


def build_compliance_metadata_condition(org_id: str, include_historical: bool = False) -> dict[str, Any]:
    """Build server-enforced RAGFlow ``metadata_condition`` payload.

    Always constrains ``org_scope`` to ``['ALL', org_id]`` (deduplicated if
    ``org_id == 'ALL'``). Unless ``include_historical`` is True, also enforces
    ``doc_status == 'active'`` so superseded/deprecated regulations never leak
    into default compliance retrieval.
    """
    normalized_org = org_id.strip()
    if not normalized_org:
        raise ValueError("Verified X-Org-Id must not be empty")

    org_values = [ORG_SCOPE_ALL] if normalized_org == ORG_SCOPE_ALL else [ORG_SCOPE_ALL, normalized_org]
    conditions: list[dict[str, Any]] = [
        {
            "name": "org_scope",
            "comparison_operator": "in",
            "value": org_values,
        }
    ]
    if not include_historical:
        conditions.append(
            {
                "name": "doc_status",
                "comparison_operator": "is",
                "value": DOC_STATUS_ACTIVE,
            }
        )
    return {
        "logic": "and",
        "conditions": conditions,
    }


def _extract_page_number(chunk: Mapping[str, Any]) -> int | None:
    """Extract 1-based page number from RAGFlow chunk metadata or positions."""
    direct_page = chunk.get("page")
    if isinstance(direct_page, int) and direct_page > 0:
        return direct_page

    page_nums = chunk.get("page_num_int")
    if isinstance(page_nums, list) and page_nums:
        first = page_nums[0]
        if isinstance(first, int):
            return first
    elif isinstance(page_nums, int):
        return page_nums

    positions = chunk.get("positions")
    if isinstance(positions, list) and positions:
        first_pos = positions[0]
        if isinstance(first_pos, (list, tuple)) and first_pos and isinstance(first_pos[0], int):
            return first_pos[0]

    return None


def format_compliance_citations(raw_chunks: list[Mapping[str, Any]], top_k: int = DEFAULT_TOP_K) -> list[dict[str, Any]]:
    """Format raw RAGFlow retrieval chunks into concise structured compliance citations."""
    citations: list[dict[str, Any]] = []
    for chunk in raw_chunks[:top_k]:
        compliance_meta = chunk.get("compliance_meta")
        if not isinstance(compliance_meta, Mapping):
            compliance_meta = {}
        doc_meta = chunk.get("document_metadata") or chunk.get("meta_fields")
        if not isinstance(doc_meta, Mapping):
            doc_meta = {}

        doc_name = (
            chunk.get("document_keyword")
            or chunk.get("docnm_kwd")
            or chunk.get("document_name")
            or chunk.get("doc_name")
            or ""
        )
        version = compliance_meta.get("version") or doc_meta.get("version") or chunk.get("version") or "unknown"
        doc_status = (
            compliance_meta.get("doc_status")
            or doc_meta.get("doc_status")
            or chunk.get("doc_status")
            or DOC_STATUS_ACTIVE
        )
        effective_date = (
            compliance_meta.get("effective_date")
            or doc_meta.get("effective_date")
            or chunk.get("effective_date")
            or ""
        )
        raw_score = compliance_meta.get(
            "arbitrated_score",
            chunk.get("arbitrated_score", chunk.get("similarity", 0.0)),
        )
        try:
            arbitrated_score = round(float(raw_score), 4)
        except (TypeError, ValueError):
            arbitrated_score = 0.0

        content = chunk.get("content") or chunk.get("content_with_weight") or ""

        citations.append(
            {
                "doc_name": str(doc_name),
                "version": str(version),
                "doc_status": str(doc_status),
                "effective_date": str(effective_date),
                "page": _extract_page_number(chunk),
                "arbitrated_score": arbitrated_score,
                "content": str(content),
            }
        )
    return citations


class InternalHMACAuthMiddleware:
    """Pure ASGI middleware enforcing internal HMAC-SHA256 authentication on MCP endpoints."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        hmac_secret: str | None = None,
        max_skew_seconds: int = HMAC_MAX_SKEW_SECONDS,
    ) -> None:
        self.app = app
        self.hmac_secret = hmac_secret
        self.max_skew_seconds = max_skew_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        path = scope.get("path", "/")

        if path == PUBLIC_HEALTH_PATH and method == "GET":
            await self.app(scope, receive, send)
            return

        start = time.perf_counter()
        raw_headers = scope.get("headers", [])
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in raw_headers
        }

        secret = get_hmac_secret(self.hmac_secret)
        valid, reason, identity = verify_internal_headers(
            headers=headers,
            method=method,
            path=path,
            secret=secret,
            max_skew_seconds=self.max_skew_seconds,
        )
        if not valid:
            latency_ms = (time.perf_counter() - start) * 1000.0
            emit_trace_log(
                trace_id=identity.get("trace_id", headers.get(HEADER_TRACE_ID, "unknown")),
                org_id=identity.get("org_id", headers.get(HEADER_ORG_ID, "unknown")),
                latency_ms=latency_ms,
                status="unauthorized",
                extra={"method": method, "path": path, "reason": reason},
            )
            response = JSONResponse(
                {"error": "unauthorized", "detail": reason},
                status_code=401,
            )
            await response(scope, receive, send)
            return

        org_token = _current_org_id.set(identity["org_id"])
        trace_token = _current_trace_id.set(identity["trace_id"])
        scope.setdefault("state", {})["org_id"] = identity["org_id"]
        scope["state"]["trace_id"] = identity["trace_id"]
        try:
            await self.app(scope, receive, send)
        finally:
            _current_org_id.reset(org_token)
            _current_trace_id.reset(trace_token)


async def default_ragflow_retrieval(
    ragflow_base_url: str,
    ragflow_api_key: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Execute POST ``{RAGFLOW_BASE_URL}/api/v1/retrieval`` against local RAGFlow."""
    url = f"{ragflow_base_url.rstrip('/')}/api/v1/retrieval"
    req_headers = {"Content-Type": "application/json", **headers}
    if ragflow_api_key:
        req_headers["Authorization"] = f"Bearer {ragflow_api_key}"

    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        resp = await client.post(url, json=payload, headers=req_headers)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Unexpected non-object JSON response from RAGFlow retrieval API")
        return data


def _parse_dataset_ids(dataset_ids: list[str] | None) -> list[str]:
    if dataset_ids is not None:
        return [d.strip() for d in dataset_ids if d and d.strip()]
    raw = os.getenv("RAGFLOW_DATASET_IDS", "")
    return [d.strip() for d in raw.split(",") if d.strip()]


def create_compliance_mcp_app(
    *,
    ragflow_base_url: str | None = None,
    ragflow_api_key: str | None = None,
    dataset_ids: list[str] | None = None,
    hmac_secret: str | None = None,
    max_skew_seconds: int = HMAC_MAX_SKEW_SECONDS,
    timeout_seconds: float = 30.0,
    retrieval_fn: RetrievalFn | None = None,
) -> Starlette:
    """Create the unified Starlette ASGI application hosting FastMCP Streamable-HTTP + SSE + /health."""
    resolved_base_url = ragflow_base_url or os.getenv("RAGFLOW_BASE_URL", DEFAULT_RAGFLOW_BASE_URL)
    resolved_api_key = ragflow_api_key if ragflow_api_key is not None else os.getenv("RAGFLOW_API_KEY", "")
    resolved_dataset_ids = _parse_dataset_ids(dataset_ids)

    async def _invoke_retrieval(payload: dict[str, Any], forward_headers: dict[str, str]) -> dict[str, Any]:
        if retrieval_fn is not None:
            return await retrieval_fn(payload, forward_headers)
        return await default_ragflow_retrieval(
            ragflow_base_url=resolved_base_url,
            ragflow_api_key=resolved_api_key,
            payload=payload,
            headers=forward_headers,
            timeout_seconds=timeout_seconds,
        )

    mcp = FastMCP(
        name=SERVICE_NAME,
        instructions="Commercial banking compliance retrieval server with server-enforced RBAC and regulation version arbitration.",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.tool(
        name=TOOL_NAME,
        description="检索商业银行现行有效的反诈、大额现金与网点合规制度原文条款，返回带生效状态、文号与页码的权威依据。",
    )
    async def search_bank_compliance(
        query: str,
        include_historical: bool = False,
        top_k: int = DEFAULT_TOP_K,
    ) -> dict[str, Any]:
        """Search commercial bank compliance clauses using server-verified org_scope and regulation status.

        NOTE: ``org_id`` is NEVER accepted from LLM arguments; it is injected strictly
        from the HMAC-verified ``X-Org-Id`` request header by ASGI middleware.
        """
        start = time.perf_counter()
        org_id = _current_org_id.get()
        trace_id = _current_trace_id.get()

        if not org_id or not trace_id:
            latency_ms = (time.perf_counter() - start) * 1000.0
            emit_trace_log(
                trace_id=trace_id or "missing",
                org_id=org_id or "missing",
                latency_ms=latency_ms,
                status="unauthorized",
                extra={"tool": TOOL_NAME, "reason": "missing_verified_request_context"},
            )
            raise PermissionError("Missing server-verified X-Org-Id or X-Trace-Id context")

        cleaned_query = (query or "").strip()
        clamped_top_k = max(MIN_TOP_K, min(MAX_TOP_K, int(top_k)))
        metadata_condition = build_compliance_metadata_condition(
            org_id=org_id,
            include_historical=bool(include_historical),
        )

        payload: dict[str, Any] = {
            "question": cleaned_query,
            "dataset_ids": resolved_dataset_ids,
            "page": 1,
            "page_size": clamped_top_k,
            "top_k": max(clamped_top_k * 8, 64),
            "similarity_threshold": 0.2,
            "vector_similarity_weight": 0.3,
            "metadata_condition": metadata_condition,
            "include_historical": bool(include_historical),
            "enable_conflict_arbitration": True,
            "caller_org_id": org_id,
        }
        forward_headers = {
            "X-Org-Id": org_id,
            "X-Trace-Id": trace_id,
        }

        try:
            raw_resp = await _invoke_retrieval(payload, forward_headers)
            code = raw_resp.get("code")
            if code not in (None, 0):
                raise RuntimeError(f"RAGFlow retrieval failed (code={code}): {raw_resp.get('message', '')}")
            data_section = raw_resp.get("data", raw_resp)
            if not isinstance(data_section, Mapping):
                data_section = {}
            raw_chunks = data_section.get("chunks", [])
            if not isinstance(raw_chunks, list):
                raw_chunks = []

            citations = format_compliance_citations(raw_chunks, top_k=clamped_top_k)
            latency_ms = (time.perf_counter() - start) * 1000.0
            emit_trace_log(
                trace_id=trace_id,
                org_id=org_id,
                latency_ms=latency_ms,
                status="ok",
                extra={
                    "tool": TOOL_NAME,
                    "include_historical": bool(include_historical),
                    "top_k": clamped_top_k,
                    "result_count": len(citations),
                },
            )
            return {
                "trace_id": trace_id,
                "org_id": org_id,
                "include_historical": bool(include_historical),
                "total": len(citations),
                "citations": citations,
            }
        except Exception as exc:
            latency_ms = (time.perf_counter() - start) * 1000.0
            emit_trace_log(
                trace_id=trace_id,
                org_id=org_id,
                latency_ms=latency_ms,
                status="error",
                extra={"tool": TOOL_NAME, "error": str(exc)},
            )
            raise

    streamable_app = mcp.streamable_http_app()
    sse_app = mcp.sse_app()

    async def health_endpoint(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "service": SERVICE_NAME,
                "tool": TOOL_NAME,
                "transports": ["streamable-http:/mcp", "sse:/sse"],
                "ragflow_base_url": resolved_base_url,
            }
        )

    routes = [
        Route(PUBLIC_HEALTH_PATH, endpoint=health_endpoint, methods=["GET"]),
        *streamable_app.routes,
        *sse_app.routes,
    ]

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            logger.info("%s started (Streamable-HTTP /mcp + SSE /sse)", SERVICE_NAME)
            yield
            logger.info("%s shutting down", SERVICE_NAME)

    app = Starlette(
        debug=False,
        routes=routes,
        middleware=[
            Middleware(
                InternalHMACAuthMiddleware,
                hmac_secret=hmac_secret,
                max_skew_seconds=max_skew_seconds,
            )
        ],
        lifespan=lifespan,
    )
    app.state.mcp = mcp
    return app


def main() -> None:
    """Run the compliance FastMCP server via Uvicorn."""
    import uvicorn

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    host = os.getenv("MCP_HOST", DEFAULT_MCP_HOST)
    port = int(os.getenv("MCP_PORT", str(DEFAULT_MCP_PORT)))
    app = create_compliance_mcp_app()
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
