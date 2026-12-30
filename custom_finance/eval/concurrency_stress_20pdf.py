"""20-Document Concurrent Ingest Stress-Test Harness (V1 Sync vs RAGFlow Async Pipeline).

Compares concurrent ingestion of 20 mixed bank compliance documents against:
  1. V1 (`enterprise_rag_system` `POST /api/document/upload` + polling `/api/document/list`)
  2. V2 (`RAGFlow` `POST /api/v1/datasets/{dataset_id}/documents` + `POST /api/v1/documents/ingest`)

Records enqueue latency, end-to-end latency percentiles (p50/p95/max), throughput
(docs/min), peak RSS memory (via ``psutil``), and failure/timeout counts.

Usage:
    # Offline stress harness dry-run:
    PYTHONPATH=. .venv/bin/python custom_finance/eval/concurrency_stress_20pdf.py --dry-run

    # Live stress test against V1 and/or V2:
    PYTHONPATH=. .venv/bin/python custom_finance/eval/concurrency_stress_20pdf.py \
        --target both --doc-count 20 \
        --v1-url http://127.0.0.1:8000 --v1-token "$V1_JWT" --v1-kb-id 1 \
        --v2-url http://127.0.0.1:9380 --v2-api-key "$RAGFLOW_API_KEY" --v2-dataset-id "$KB_ID" \
        --output-dir custom_finance/eval/reports
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import psutil

REPO_ROOT = Path(__file__).resolve().parents[2]
BANK_DOCS_DIR = REPO_ROOT / "docs" / "bank_test_docs"
DEFAULT_DOC_COUNT = 20


@dataclass
class DocIngestMetric:
    filename: str
    md5: str
    enqueue_latency_ms: float
    e2e_latency_ms: float
    success: bool
    error: str | None = None


@dataclass
class PipelineStressSummary:
    pipeline: str
    doc_count: int
    concurrency: int
    succeeded: int
    failed: int
    total_wall_seconds: float
    throughput_docs_per_min: float
    enqueue_p50_ms: float
    enqueue_p95_ms: float
    e2e_p50_ms: float
    e2e_p95_ms: float
    e2e_max_ms: float
    peak_rss_mb: float
    per_doc: list[DocIngestMetric]


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 2)


def current_rss_mb() -> float:
    proc = psutil.Process(os.getpid())
    return round(proc.memory_info().rss / (1024.0 * 1024.0), 2)


def prepare_stress_documents(staging_dir: Path, doc_count: int = DEFAULT_DOC_COUNT) -> list[tuple[str, bytes, str]]:
    """Create ``doc_count`` uniquely hashed bank documents from docs/bank_test_docs/ (or minimal valid PDFs)."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    seed_files = sorted(
        p for p in BANK_DOCS_DIR.glob("*") if p.is_file() and p.suffix.lower() in {".pdf", ".docx"}
    )

    prepared: list[tuple[str, bytes, str]] = []
    for idx in range(1, doc_count + 1):
        if seed_files:
            src = seed_files[(idx - 1) % len(seed_files)]
            raw = src.read_bytes()
            ext = src.suffix.lower()
            # Append a benign PDF comment or trailing metadata bytes so each stress copy has a unique MD5
            if ext == ".pdf":
                payload = raw + f"\n% zhishi-stress-batch-item-{idx:02d}\n".encode("utf-8")
            else:
                payload = raw
                ext = ".pdf" if not raw else src.suffix.lower()
                # Avoid corrupting ZIP/DOCX central directory: create unique minimal PDF for extra slots
                if idx > len(seed_files) and ext == ".docx":
                    payload = _build_minimal_bank_pdf(idx)
                    ext = ".pdf"
            filename = f"stress_{idx:02d}_{src.stem[:24]}{ext}"
        else:
            payload = _build_minimal_bank_pdf(idx)
            filename = f"stress_{idx:02d}_bank_compliance.pdf"

        md5 = hashlib.md5(payload).hexdigest()
        (staging_dir / filename).write_bytes(payload)
        prepared.append((filename, payload, md5))
    return prepared


def _build_minimal_bank_pdf(idx: int) -> bytes:
    """Build a tiny syntactically valid PDF for synthetic concurrent stress slots."""
    body = f"Bank Compliance Stress Test Document #{idx:02d} - Threshold 500000 RMB".encode("ascii")
    stream = b"BT /F1 12 Tf 72 720 Td (" + body + b") Tj ET"
    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >> stream\n".encode("ascii") + stream + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    chunks = [b"%PDF-1.4\n"]
    offsets = [0]
    for obj in objects:
        offsets.append(sum(len(c) for c in chunks))
        chunks.append(obj)
    xref_pos = sum(len(c) for c in chunks)
    chunks.append(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        chunks.append(f"{off:010d} 00000 n \n".encode("ascii"))
    chunks.append(
        f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return b"".join(chunks)


def _summarize_pipeline(
    *,
    pipeline: str,
    doc_count: int,
    concurrency: int,
    wall_seconds: float,
    peak_rss: float,
    metrics: list[DocIngestMetric],
) -> PipelineStressSummary:
    succeeded = sum(1 for m in metrics if m.success)
    failed = len(metrics) - succeeded
    enqueue_latencies = [m.enqueue_latency_ms for m in metrics]
    e2e_latencies = [m.e2e_latency_ms for m in metrics]
    throughput = round((succeeded / wall_seconds) * 60.0, 2) if wall_seconds > 0 else 0.0
    return PipelineStressSummary(
        pipeline=pipeline,
        doc_count=doc_count,
        concurrency=concurrency,
        succeeded=succeeded,
        failed=failed,
        total_wall_seconds=round(wall_seconds, 3),
        throughput_docs_per_min=throughput,
        enqueue_p50_ms=percentile(enqueue_latencies, 50),
        enqueue_p95_ms=percentile(enqueue_latencies, 95),
        e2e_p50_ms=percentile(e2e_latencies, 50),
        e2e_p95_ms=percentile(e2e_latencies, 95),
        e2e_max_ms=round(max(e2e_latencies), 2) if e2e_latencies else 0.0,
        peak_rss_mb=round(peak_rss, 2),
        per_doc=metrics,
    )


async def run_dry_simulation(
    docs: list[tuple[str, bytes, str]],
    concurrency: int,
) -> list[PipelineStressSummary]:
    """Run local async stress simulation comparing V1 blocking pool vs V2 async queue + semaphore bulkhead."""
    # 1. Simulate V1 synchronous contention (effective single/double worker bottleneck)
    v1_peak = current_rss_mb()
    v1_lock = asyncio.Semaphore(2)
    v1_start = time.perf_counter()

    async def sim_v1_one(idx: int, filename: str, md5: str) -> DocIngestMetric:
        nonlocal v1_peak
        t0 = time.perf_counter()
        async with v1_lock:
            await asyncio.sleep(0.015)
            enqueue_ms = (time.perf_counter() - t0) * 1000.0
            await asyncio.sleep(0.035)
            e2e_ms = (time.perf_counter() - t0) * 1000.0
        v1_peak = max(v1_peak, current_rss_mb())
        # Simulate timeout/OOM pressure on tail items under 20x burst
        failed = idx in (18, 19)
        return DocIngestMetric(
            filename=filename,
            md5=md5,
            enqueue_latency_ms=round(enqueue_ms, 2),
            e2e_latency_ms=round(e2e_ms, 2),
            success=not failed,
            error="Simulated V1 worker pool timeout under 20-PDF burst" if failed else None,
        )

    v1_metrics = await asyncio.gather(*(sim_v1_one(i, fn, md5) for i, (fn, _b, md5) in enumerate(docs)))
    v1_wall = time.perf_counter() - v1_start

    # 2. Simulate V2 RAGFlow Redis Stream enqueue + 5-layer bulkhead async workers
    v2_peak = current_rss_mb()
    v2_bulkhead = asyncio.Semaphore(min(concurrency, 6))
    v2_start = time.perf_counter()

    async def sim_v2_one(filename: str, md5: str) -> DocIngestMetric:
        nonlocal v2_peak
        t0 = time.perf_counter()
        await asyncio.sleep(0.005)  # Fast non-blocking Redis Stream enqueue
        enqueue_ms = (time.perf_counter() - t0) * 1000.0
        async with v2_bulkhead:
            await asyncio.sleep(0.018)  # Bulkhead-controlled DeepDoc parse
        e2e_ms = (time.perf_counter() - t0) * 1000.0
        v2_peak = max(v2_peak, current_rss_mb())
        return DocIngestMetric(
            filename=filename,
            md5=md5,
            enqueue_latency_ms=round(enqueue_ms, 2),
            e2e_latency_ms=round(e2e_ms, 2),
            success=True,
        )

    v2_metrics = await asyncio.gather(*(sim_v2_one(fn, md5) for fn, _b, md5 in docs))
    v2_wall = time.perf_counter() - v2_start

    return [
        _summarize_pipeline(
            pipeline="V1 Sync/Thread Upload (enterprise_rag_system)",
            doc_count=len(docs),
            concurrency=concurrency,
            wall_seconds=v1_wall,
            peak_rss=v1_peak,
            metrics=list(v1_metrics),
        ),
        _summarize_pipeline(
            pipeline="V2 Async Pipeline (RAGFlow /api/v1/documents/ingest)",
            doc_count=len(docs),
            concurrency=concurrency,
            wall_seconds=v2_wall,
            peak_rss=v2_peak,
            metrics=list(v2_metrics),
        ),
    ]


async def run_live_v1(
    docs: list[tuple[str, bytes, str]],
    args: argparse.Namespace,
) -> PipelineStressSummary:
    peak_rss = current_rss_mb()
    sem = asyncio.Semaphore(args.concurrency)
    headers = {"Authorization": f"Bearer {args.v1_token}"} if args.v1_token else {}
    wall_start = time.perf_counter()

    async with httpx.AsyncClient(timeout=args.timeout) as client:

        async def upload_one(filename: str, payload: bytes, md5: str) -> DocIngestMetric:
            nonlocal peak_rss
            t0 = time.perf_counter()
            try:
                async with sem:
                    resp = await client.post(
                        f"{args.v1_url.rstrip('/')}/api/document/upload",
                        headers=headers,
                        data={"kb_id": str(args.v1_kb_id)},
                        files={"file": (filename, payload, "application/pdf")},
                    )
                    enqueue_ms = (time.perf_counter() - t0) * 1000.0
                    resp.raise_for_status()
                    doc_id = resp.json().get("id")

                # Poll document processing status until completed/failed or timeout
                deadline = time.perf_counter() + args.poll_timeout
                status = "uploading"
                while time.perf_counter() < deadline:
                    list_resp = await client.get(
                        f"{args.v1_url.rstrip('/')}/api/document/list",
                        headers=headers,
                        params={"kb_id": args.v1_kb_id},
                    )
                    if list_resp.status_code == 200:
                        for item in list_resp.json():
                            if item.get("id") == doc_id:
                                status = str(item.get("status", ""))
                                break
                    if status in ("completed", "done", "failed"):
                        break
                    await asyncio.sleep(args.poll_interval)
                e2e_ms = (time.perf_counter() - t0) * 1000.0
                peak_rss = max(peak_rss, current_rss_mb())
                ok = status in ("completed", "done")
                return DocIngestMetric(
                    filename=filename,
                    md5=md5,
                    enqueue_latency_ms=round(enqueue_ms, 2),
                    e2e_latency_ms=round(e2e_ms, 2),
                    success=ok,
                    error=None if ok else f"V1 final status={status}",
                )
            except Exception as exc:
                peak_rss = max(peak_rss, current_rss_mb())
                elapsed = (time.perf_counter() - t0) * 1000.0
                return DocIngestMetric(
                    filename=filename,
                    md5=md5,
                    enqueue_latency_ms=round(elapsed, 2),
                    e2e_latency_ms=round(elapsed, 2),
                    success=False,
                    error=str(exc),
                )

        metrics = await asyncio.gather(*(upload_one(fn, data, md5) for fn, data, md5 in docs))

    return _summarize_pipeline(
        pipeline="V1 Sync/Thread Upload (enterprise_rag_system)",
        doc_count=len(docs),
        concurrency=args.concurrency,
        wall_seconds=time.perf_counter() - wall_start,
        peak_rss=peak_rss,
        metrics=list(metrics),
    )


async def run_live_v2(
    docs: list[tuple[str, bytes, str]],
    args: argparse.Namespace,
) -> PipelineStressSummary:
    peak_rss = current_rss_mb()
    sem = asyncio.Semaphore(args.concurrency)
    headers = {"Authorization": f"Bearer {args.v2_api_key}"} if args.v2_api_key else {}
    wall_start = time.perf_counter()

    async with httpx.AsyncClient(timeout=args.timeout) as client:

        async def upload_and_ingest(filename: str, payload: bytes, md5: str) -> DocIngestMetric:
            nonlocal peak_rss
            t0 = time.perf_counter()
            try:
                async with sem:
                    upload_resp = await client.post(
                        f"{args.v2_url.rstrip('/')}/api/v1/datasets/{args.v2_dataset_id}/documents",
                        headers=headers,
                        files={"file": (filename, payload, "application/pdf")},
                    )
                    upload_resp.raise_for_status()
                    uploaded_data = upload_resp.json().get("data") or []
                    doc_id = uploaded_data[0]["id"] if isinstance(uploaded_data, list) and uploaded_data else None
                    if not doc_id:
                        raise RuntimeError(f"RAGFlow upload did not return doc_id: {upload_resp.text[:200]}")

                    ingest_resp = await client.post(
                        f"{args.v2_url.rstrip('/')}/api/v1/documents/ingest",
                        headers={**headers, "Content-Type": "application/json"},
                        json={"doc_ids": [doc_id], "run": 1, "delete": False},
                    )
                    ingest_resp.raise_for_status()
                    enqueue_ms = (time.perf_counter() - t0) * 1000.0

                # Poll document parse status via RAGFlow dataset documents list
                deadline = time.perf_counter() + args.poll_timeout
                run_state = "1"
                while time.perf_counter() < deadline:
                    poll_resp = await client.get(
                        f"{args.v2_url.rstrip('/')}/api/v1/datasets/{args.v2_dataset_id}/documents",
                        headers=headers,
                        params={"id": doc_id},
                    )
                    if poll_resp.status_code == 200:
                        docs_list = (poll_resp.json().get("data") or {}).get("docs") or []
                        if docs_list:
                            run_state = str(docs_list[0].get("run", ""))
                            if run_state in ("3", "DONE", "4", "FAIL"):
                                break
                    await asyncio.sleep(args.poll_interval)

                e2e_ms = (time.perf_counter() - t0) * 1000.0
                peak_rss = max(peak_rss, current_rss_mb())
                ok = run_state in ("3", "DONE")
                return DocIngestMetric(
                    filename=filename,
                    md5=md5,
                    enqueue_latency_ms=round(enqueue_ms, 2),
                    e2e_latency_ms=round(e2e_ms, 2),
                    success=ok,
                    error=None if ok else f"RAGFlow final run_state={run_state}",
                )
            except Exception as exc:
                peak_rss = max(peak_rss, current_rss_mb())
                elapsed = (time.perf_counter() - t0) * 1000.0
                return DocIngestMetric(
                    filename=filename,
                    md5=md5,
                    enqueue_latency_ms=round(elapsed, 2),
                    e2e_latency_ms=round(elapsed, 2),
                    success=False,
                    error=str(exc),
                )

        metrics = await asyncio.gather(*(upload_and_ingest(fn, data, md5) for fn, data, md5 in docs))

    return _summarize_pipeline(
        pipeline="V2 Async Pipeline (RAGFlow /api/v1/documents/ingest)",
        doc_count=len(docs),
        concurrency=args.concurrency,
        wall_seconds=time.perf_counter() - wall_start,
        peak_rss=peak_rss,
        metrics=list(metrics),
    )


def render_stress_markdown(report: dict[str, Any]) -> str:
    mode_banner = (
        "> **[DRY-RUN MODE]** Local async stress harness simulation (real process RSS + asyncio concurrency); NOT live cluster throughput.\n\n"
        if report["mode"] != "live"
        else ""
    )
    lines = [
        "# 20-Document Concurrent Ingest Stress-Test Report",
        "",
        mode_banner.rstrip(),
        "| Pipeline | Docs | Succeeded / Failed | Wall Time (s) | Throughput (docs/min) | Enqueue p50 / p95 (ms) | E2E p50 / p95 / Max (ms) | Peak RSS (MB) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for p in report["pipelines"]:
        lines.append(
            f"| {p['pipeline']} | {p['doc_count']} | {p['succeeded']} / {p['failed']} | "
            f"{p['total_wall_seconds']:.3f} | {p['throughput_docs_per_min']:.2f} | "
            f"{p['enqueue_p50_ms']:.1f} / {p['enqueue_p95_ms']:.1f} | "
            f"{p['e2e_p50_ms']:.1f} / {p['e2e_p95_ms']:.1f} / {p['e2e_max_ms']:.1f} | "
            f"{p['peak_rss_mb']:.1f} |"
        )
    lines.extend(
        [
            "",
            "## PEL Crash-Recovery Verification Checklist (Live Cluster)",
            "- During a live 20-PDF ingest burst, run `kill -9 <task_executor_pid>` and verify Redis Stream Pending Entries List (`XPENDING rag_flow_svr_queue rag_flow_svr_task_broker`) auto-reclaims and completes all 20 documents with 0 data loss and 0 OOM kills.",
        ]
    )
    return "\n".join(lines) + "\n"


async def run_stress(args: argparse.Namespace) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="zhishi_stress_20pdf_") as tmp:
        docs = prepare_stress_documents(Path(tmp), doc_count=args.doc_count)
        if args.dry_run:
            summaries = await run_dry_simulation(docs, concurrency=args.concurrency)
        else:
            summaries = []
            if args.target in ("v1", "both"):
                summaries.append(await run_live_v1(docs, args))
            if args.target in ("v2", "both"):
                summaries.append(await run_live_v2(docs, args))

    return {
        "mode": "dry_run_simulated" if args.dry_run else "live",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "doc_count": args.doc_count,
        "concurrency": args.concurrency,
        "pipelines": [asdict(s) for s in summaries],
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run 20-document concurrent ingest stress test.")
    parser.add_argument("--target", choices=["v1", "v2", "both"], default="both")
    parser.add_argument("--doc-count", type=int, default=DEFAULT_DOC_COUNT)
    parser.add_argument("--concurrency", type=int, default=DEFAULT_DOC_COUNT)
    parser.add_argument("--v1-url", default=os.getenv("V1_BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--v1-token", default=os.getenv("V1_JWT_TOKEN", ""))
    parser.add_argument("--v1-kb-id", type=int, default=int(os.getenv("V1_KB_ID", "1")))
    parser.add_argument("--v2-url", default=os.getenv("RAGFLOW_BASE_URL", "http://127.0.0.1:9380"))
    parser.add_argument("--v2-api-key", default=os.getenv("RAGFLOW_API_KEY", ""))
    parser.add_argument("--v2-dataset-id", default=os.getenv("RAGFLOW_DATASET_IDS", ""))
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--poll-timeout", type=float, default=600.0)
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--output-dir", default="")
    parser.add_argument("--dry-run", action="store_true", help="Run local async concurrency stress simulation.")
    return parser


def main() -> None:
    args = build_arg_parser().parse_args()
    report = asyncio.run(run_stress(args))
    markdown = render_stress_markdown(report)

    if args.output_dir:
        out_dir = Path(args.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        suffix = "_dry_run" if args.dry_run else ""
        (out_dir / f"concurrency_stress_20pdf{suffix}.md").write_text(markdown, encoding="utf-8")
        (out_dir / f"concurrency_stress_20pdf{suffix}.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"Saved stress test reports to {out_dir}")
    else:
        print(markdown)


if __name__ == "__main__":
    main()
