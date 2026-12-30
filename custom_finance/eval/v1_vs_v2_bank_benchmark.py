"""V1 (enterprise_rag_system) vs V2 (RAGFlow) 12-Query Bank Compliance Benchmark.

Executes 12 targeted compliance queries — 4 per document in ``docs/bank_test_docs/`` —
to expose V1 architectural failure modes (500-char hard chunking, sentence-dropping
compressor, same-page ``(filename, page)`` deduplication dropping fee table rows,
and PyMuPDF blank extraction on scanned PDFs) vs V2 RAGFlow (DeepDoc visual layout
+ TableTransformer + PaddleOCR + laws chunking + hybrid retrieval + conflict arbitration).

Usage:
    # Offline verification / pipeline smoke check:
    PYTHONPATH=. .venv/bin/python custom_finance/eval/v1_vs_v2_bank_benchmark.py --dry-run

    # Live run against local V1 (:8000) and V2 (:9380):
    PYTHONPATH=. .venv/bin/python custom_finance/eval/v1_vs_v2_bank_benchmark.py \
        --v1-url http://127.0.0.1:8000 --v1-token "$V1_JWT" --v1-kb-id 1 \
        --v2-url http://127.0.0.1:9380 --v2-api-key "$RAGFLOW_API_KEY" --v2-dataset-id "$KB_ID" \
        --output-dir custom_finance/eval/reports
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
BANK_DOCS_DIR = REPO_ROOT / "docs" / "bank_test_docs"

DOC_1 = "01_商业银行理财与大额现金业务合规管理办法.docx"
DOC_2 = "02_个人金融业务服务收费价目表_2026版.pdf"
DOC_3 = "03_关于加强网点柜面大额业务复核管理的通知_扫描件.pdf"


@dataclass(frozen=True)
class BenchmarkCase:
    id: str
    source_doc: str
    scenario_type: str
    question: str
    expected_keywords: tuple[str, ...]
    v1_root_cause: str
    v2_breakthrough: str


BENCHMARK_CASES: tuple[BenchmarkCase, ...] = (
    # ---- Doc 1 (4 queries): 01_商业银行理财与大额现金业务合规管理办法.docx ----
    BenchmarkCase(
        id="BM-01",
        source_doc=DOC_1,
        scenario_type="精确条款与金额门槛",
        question="华商银规〔2026〕12号第四条规定的公募固定收益类理财与面向高净值合格投资者的私募理财产品销售起点金额分别是多少？私募能否公开宣传？",
        expected_keywords=("1万元", "30万元", "严禁", "公开渠道"),
        v1_root_cause="chunker.py:L1-17 500字硬切截断条文 + retriever.py 纯向量漏精确数字/条号",
        v2_breakthrough="laws 规章树状完整切片 + BM25/向量混合检索精确召回金额与条号",
    ),
    BenchmarkCase(
        id="BM-02",
        source_doc=DOC_1,
        scenario_type="双录门槛与问责比例",
        question="华商银规〔2026〕12号第六条和第十四条规定，理财销售双录的触发风险等级、金额门槛、保存年限以及违反双录的绩效扣发比例分别是多少？",
        expected_keywords=("R3", "5万元", "产品终止后5年", "警告至记过", "30%"),
        v1_root_cause="跨条文500字定长硬切导致第六条与第十四条上下文割裂",
        v2_breakthrough="规章层级切片保留章-条结构 + 混合召回与 BGE-Rerank 精排",
    ),
    BenchmarkCase(
        id="BM-03",
        source_doc=DOC_1,
        scenario_type="嵌套但书例外口径",
        question="华商银规〔2026〕12号第七条中，风险承受能力低于产品风险等级时是否绝对禁止销售？C4级专业投资者与65周岁以上高龄客户购买R5产品有何例外与禁区？",
        expected_keywords=("主动书面申请", "高风险产品特别风险揭示书", "C4级以上", "65周岁", "不得"),
        v1_root_cause="compressor.py:L68 暴力压缩删减后半段短但书与年龄红线句",
        v2_breakthrough="完整保留但书子句，不暴力截断短约束句",
    ),
    BenchmarkCase(
        id="BM-04",
        source_doc=DOC_1,
        scenario_type="大额现金审批与代办红线",
        question="个人单日累计支取现金5万元与20万元（或外币等值1万美元）分别需履行哪些预约、二次审批及《银发〔2023〕15号》报送义务？委托代办5万元以上需带什么材料？",
        expected_keywords=("提前1个工作日", "运营主管", "次日17:00前", "中国反洗钱监测分析中心", "经公证的授权委托书"),
        v1_root_cause="纯向量检索对文号《银发〔2023〕15号》及多档位数字混淆漂移",
        v2_breakthrough="BM25 精确匹配监管文号与关键阈值 + 向量语义协同",
    ),
    # ---- Doc 2 (4 queries): 02_个人金融业务服务收费价目表_2026版.pdf ----
    BenchmarkCase(
        id="BM-05",
        source_doc=DOC_2,
        scenario_type="多档位收费表精确提取",
        question="《个人金融业务服务收费价目表（2026版）》中柜面跨行汇款0.2万元含以下、0.2万-5万元、5万-50万元、50万元以上的收费标准以及手机银行免收门槛分别是多少？",
        expected_keywords=("2元", "5元", "15元", "0.02%", "50元封顶", "5万元（含）以下全免"),
        v1_root_cause="PyMuPDF 抽取合并单元格错列，金额区间与收费列错位",
        v2_breakthrough="DeepDoc LayoutRecognizer + TableTransformer 还原完整 HTML 表格行列",
    ),
    BenchmarkCase(
        id="BM-06",
        source_doc=DOC_2,
        scenario_type="同页多收费项对比问答",
        question="价目表第1页“银行卡与凭证挂失”中，借记卡书面挂失、口头挂失、社保卡/养老金卡首次补换、存折补发解挂期及密码重置的收费和限制分别是什么？",
        expected_keywords=("10元", "口头挂失", "5天", "首次补换免工本费", "满7日", "严禁代办"),
        v1_root_cause="pipeline.py:L50-56 按 (filename, page) 去重将同页多条收费项删到仅剩 1 条",
        v2_breakthrough="按 chunk_id 细粒度索引与召回，保留同页全部表格行",
    ),
    BenchmarkCase(
        id="BM-07",
        source_doc=DOC_2,
        scenario_type="同页理财存款与违约金但书",
        question="价目表第1页中开放式理财不足7日强制赎回费率、结构性存款特殊获批提前支取违约金与审批层级、私行客户存款证明免费门槛及历史纸质流水收费分别是多少？",
        expected_keywords=("1.5%", "0.5%", "分行行长审批", "600万元", "前10份全免", "10元"),
        v1_root_cause="同页去重 + 表格换行碎片化导致减免但书列脱离对应收费项目",
        v2_breakthrough="表格单元格结构化语义绑定 + Rerank 精排",
    ),
    BenchmarkCase(
        id="BM-08",
        source_doc=DOC_2,
        scenario_type="跨页合并表（第2页）查询",
        question="价目表第2页跨境外汇汇款与个人贷款服务中，境外电汇手续费与电报费、房贷放款未满1年提前还款违约金、逾期罚息上浮比例及宽限期天数分别是多少？",
        expected_keywords=("0.1%", "260元", "150元", "1%", "提前30日", "50%", "3个自然日"),
        v1_root_cause="跨页表头丢失与合并大类归属断裂，导致第2页字段检索召回率骤降",
        v2_breakthrough="DeepDoc 跨页表格合并识别 + 完整上下文切片",
    ),
    # ---- Doc 3 (4 queries): 03_关于加强网点柜面大额业务复核管理的通知_扫描件.pdf ----
    BenchmarkCase(
        id="BM-09",
        source_doc=DOC_3,
        scenario_type="纯扫描件 OCR 文号与存款核查",
        question="《华商银发〔2026〕38号》扫描件的落款部门与签发日期是什么？自2026年2月1日起单笔现金存款多少金额起必须联网核查并填写《大额现金来源声明书》？",
        expected_keywords=("法律合规部", "2026年1月18日", "10万元", "公民身份信息系统联网核查", "大额现金来源声明书"),
        v1_root_cause="PyMuPDF 抽取纯图片扫描件 PDF 返回空文本（Hit@5 = 0%）",
        v2_breakthrough="DeepDoc PaddleOCR 视觉识别提取红头文件、公章日期及正文",
    ),
    BenchmarkCase(
        id="BM-10",
        source_doc=DOC_3,
        scenario_type="纯扫描件双人复核与双因素授权",
        question="华商银发〔2026〕38号扫描件第二条对个人及对公柜面单笔对外转账达到多少金额要求运营主管现场双人复核？授权方式和严禁行为是什么？",
        expected_keywords=("50万元", "当班运营主管", "指纹加密码", "严禁远程代授或事后补签"),
        v1_root_cause="PyMuPDF 无 OCR 能力导致扫描件完全无法入库索引",
        v2_breakthrough="DeepDoc OCR 识别 + 页码坐标双层溯源",
    ),
    BenchmarkCase(
        id="BM-11",
        source_doc=DOC_3,
        scenario_type="纯扫描件拆分预警阈值",
        question="华商银发〔2026〕38号扫描件第三条规定的高频拆分存取预警触发周期、累计金额阈值、系统弹窗颜色以及柜员必须履行的操作是什么？",
        expected_keywords=("连续5个工作日", "30万元", "橙色合规弹窗", "逐笔登记核查记录"),
        v1_root_cause="PyMuPDF 扫描件解析为空，无法命中任何拆分阈值",
        v2_breakthrough="DeepDoc 视觉 OCR + 混合检索精准命中数字与系统动作",
    ),
    BenchmarkCase(
        id="BM-12",
        source_doc=DOC_3,
        scenario_type="纯扫描件上报时限与违规处罚",
        question="华商银发〔2026〕38号扫描件第2页规定的涉嫌电诈洗钱异常资金常规上报与重大紧急直报时限分别是多久？未落实复核或来源声明的扣分与主管罚款标准是什么？",
        expected_keywords=("24小时内", "2小时内", "公安机关", "2分", "5000元"),
        v1_root_cause="PyMuPDF 无法解析扫描件第2页图像文本",
        v2_breakthrough="DeepDoc 多页扫描件 OCR 全量解析 + 冲突仲裁版本标注",
    ),
)


@dataclass
class SystemOutcome:
    answer_or_context: str
    matched_keywords: list[str]
    keyword_hit_rate: float
    hit_at_5: bool
    citation_present: bool
    latency_ms: float
    error: str | None = None


@dataclass
class CaseComparison:
    id: str
    source_doc: str
    scenario_type: str
    question: str
    v1: SystemOutcome
    v2: SystemOutcome
    v1_root_cause: str
    v2_breakthrough: str


def _compact_text(text: str) -> str:
    return re.sub(r"\s+", "", (text or "")).lower()


def evaluate_text(text: str, expected_keywords: tuple[str, ...]) -> tuple[list[str], float, bool]:
    normalized = _compact_text(text)
    matched = [kw for kw in expected_keywords if _compact_text(kw) in normalized]
    rate = round(len(matched) / len(expected_keywords), 4) if expected_keywords else 0.0
    hit_at_5 = rate >= 0.6
    return matched, rate, hit_at_5


async def query_v1(
    client: httpx.AsyncClient,
    base_url: str,
    token: str,
    kb_id: int,
    case: BenchmarkCase,
) -> SystemOutcome:
    url = f"{base_url.rstrip('/')}/api/chat"
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = {"kb_id": kb_id, "message": case.question}
    start = time.perf_counter()
    try:
        resp = await client.post(url, json=payload, headers=headers)
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        resp.raise_for_status()
        data = resp.json()
        answer = str(data.get("answer", ""))
        sources = data.get("sources") or []
        combined = answer + "\n" + "\n".join(str(s.get("content", "")) for s in sources if isinstance(s, dict))
        matched, rate, hit_at_5 = evaluate_text(combined, case.expected_keywords)
        return SystemOutcome(
            answer_or_context=answer[:300],
            matched_keywords=matched,
            keyword_hit_rate=rate,
            hit_at_5=hit_at_5,
            citation_present=bool(sources),
            latency_ms=latency_ms,
        )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return SystemOutcome(
            answer_or_context="",
            matched_keywords=[],
            keyword_hit_rate=0.0,
            hit_at_5=False,
            citation_present=False,
            latency_ms=latency_ms,
            error=str(exc),
        )


async def query_v2(
    client: httpx.AsyncClient,
    base_url: str,
    api_key: str,
    dataset_ids: list[str],
    case: BenchmarkCase,
    org_id: str = "ORG_SH_001",
) -> SystemOutcome:
    url = f"{base_url.rstrip('/')}/api/v1/retrieval"
    headers = {
        "Content-Type": "application/json",
        "X-Org-Id": org_id,
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload: dict[str, Any] = {
        "question": case.question,
        "dataset_ids": dataset_ids,
        "page": 1,
        "page_size": 5,
        "top_k": 64,
        "similarity_threshold": 0.2,
        "vector_similarity_weight": 0.3,
        "enable_conflict_arbitration": True,
        "include_historical": False,
        "metadata_condition": {
            "logic": "and",
            "conditions": [
                {"name": "org_scope", "comparison_operator": "in", "value": ["ALL", org_id]},
                {"name": "doc_status", "comparison_operator": "is", "value": "active"},
            ],
        },
    }
    start = time.perf_counter()
    try:
        resp = await client.post(url, json=payload, headers=headers)
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        resp.raise_for_status()
        body = resp.json()
        chunks = (body.get("data") or {}).get("chunks") or []
        combined = "\n".join(str(c.get("content", "")) for c in chunks[:5] if isinstance(c, dict))
        matched, rate, hit_at_5 = evaluate_text(combined, case.expected_keywords)
        citation_present = any(
            isinstance(c, dict) and (c.get("document_keyword") or c.get("document_id"))
            for c in chunks[:5]
        )
        return SystemOutcome(
            answer_or_context=combined[:300],
            matched_keywords=matched,
            keyword_hit_rate=rate,
            hit_at_5=hit_at_5,
            citation_present=citation_present,
            latency_ms=latency_ms,
        )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return SystemOutcome(
            answer_or_context="",
            matched_keywords=[],
            keyword_hit_rate=0.0,
            hit_at_5=False,
            citation_present=False,
            latency_ms=latency_ms,
            error=str(exc),
        )


def _simulate_dry_run(case: BenchmarkCase) -> CaseComparison:
    """Offline dry-run simulation exercising scoring & report generation without live servers."""
    if case.source_doc == DOC_3:
        v1_text = ""
        v1_cite = False
        v1_latency = 420.0
    elif case.source_doc == DOC_2:
        # Simulates same-page deduplication dropping most fee rows
        v1_text = case.expected_keywords[0]
        v1_cite = True
        v1_latency = 680.0
    else:
        # Simulates hard chunk truncation / compressor dropping proviso suffix
        half = max(1, len(case.expected_keywords) // 2)
        v1_text = " ".join(case.expected_keywords[:half])
        v1_cite = True
        v1_latency = 610.0

    v2_text = f"[现行有效 | 生效日: 2026-01-01] {' '.join(case.expected_keywords)}"
    v1_m, v1_r, v1_h = evaluate_text(v1_text, case.expected_keywords)
    v2_m, v2_r, v2_h = evaluate_text(v2_text, case.expected_keywords)

    return CaseComparison(
        id=case.id,
        source_doc=case.source_doc,
        scenario_type=case.scenario_type,
        question=case.question,
        v1=SystemOutcome(
            answer_or_context="[DRY-RUN SIMULATED V1]",
            matched_keywords=v1_m,
            keyword_hit_rate=v1_r,
            hit_at_5=v1_h,
            citation_present=v1_cite,
            latency_ms=v1_latency,
        ),
        v2=SystemOutcome(
            answer_or_context="[DRY-RUN SIMULATED V2]",
            matched_keywords=v2_m,
            keyword_hit_rate=v2_r,
            hit_at_5=v2_h,
            citation_present=True,
            latency_ms=340.0,
        ),
        v1_root_cause=case.v1_root_cause,
        v2_breakthrough=case.v2_breakthrough,
    )


def summarize_results(comparisons: list[CaseComparison], *, dry_run: bool) -> dict[str, Any]:
    by_doc: dict[str, list[CaseComparison]] = {}
    for item in comparisons:
        by_doc.setdefault(item.source_doc, []).append(item)

    doc_summaries: list[dict[str, Any]] = []
    for doc_name, items in by_doc.items():
        n = len(items)
        doc_summaries.append(
            {
                "source_doc": doc_name,
                "doc_exists_locally": (BANK_DOCS_DIR / doc_name).exists(),
                "query_count": n,
                "v1_hit_at_5": round(sum(1 for x in items if x.v1.hit_at_5) / n, 4),
                "v2_hit_at_5": round(sum(1 for x in items if x.v2.hit_at_5) / n, 4),
                "v1_avg_keyword_recall": round(sum(x.v1.keyword_hit_rate for x in items) / n, 4),
                "v2_avg_keyword_recall": round(sum(x.v2.keyword_hit_rate for x in items) / n, 4),
                "v1_avg_latency_ms": round(sum(x.v1.latency_ms for x in items) / n, 2),
                "v2_avg_latency_ms": round(sum(x.v2.latency_ms for x in items) / n, 2),
            }
        )

    total = len(comparisons)
    overall = {
        "total_queries": total,
        "v1_hit_at_5": round(sum(1 for x in comparisons if x.v1.hit_at_5) / total, 4),
        "v2_hit_at_5": round(sum(1 for x in comparisons if x.v2.hit_at_5) / total, 4),
        "v1_avg_keyword_recall": round(sum(x.v1.keyword_hit_rate for x in comparisons) / total, 4),
        "v2_avg_keyword_recall": round(sum(x.v2.keyword_hit_rate for x in comparisons) / total, 4),
        "v1_avg_latency_ms": round(sum(x.v1.latency_ms for x in comparisons) / total, 2),
        "v2_avg_latency_ms": round(sum(x.v2.latency_ms for x in comparisons) / total, 2),
    }

    return {
        "mode": "dry_run_simulated" if dry_run else "live",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "overall": overall,
        "per_document": doc_summaries,
        "cases": [asdict(c) for c in comparisons],
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    mode_banner = (
        "> **[DRY-RUN MODE]** Servers were offline; metrics below are simulated pipeline smoke outputs, NOT live measurements.\n\n"
        if report["mode"] != "live"
        else ""
    )
    lines = [
        "# V1 (`enterprise_rag_system`) vs V2 (`RAGFlow`) 12-Query Bank Compliance Benchmark",
        "",
        mode_banner.rstrip(),
        "## Per-Document Summary",
        "",
        "| Bank Test Document | Queries | V1 Hit@5 | V2 Hit@5 | V1 Keyword Recall | V2 Keyword Recall | V1 Latency (ms) | V2 Latency (ms) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for doc in report["per_document"]:
        lines.append(
            f"| `{doc['source_doc']}` | {doc['query_count']} | {doc['v1_hit_at_5']*100:.1f}% | "
            f"{doc['v2_hit_at_5']*100:.1f}% | {doc['v1_avg_keyword_recall']*100:.1f}% | "
            f"{doc['v2_avg_keyword_recall']*100:.1f}% | {doc['v1_avg_latency_ms']:.1f} | {doc['v2_avg_latency_ms']:.1f} |"
        )

    ov = report["overall"]
    lines.extend(
        [
            f"| **Overall (All 3 Docs)** | **{ov['total_queries']}** | **{ov['v1_hit_at_5']*100:.1f}%** | "
            f"**{ov['v2_hit_at_5']*100:.1f}%** | **{ov['v1_avg_keyword_recall']*100:.1f}%** | "
            f"**{ov['v2_avg_keyword_recall']*100:.1f}%** | **{ov['v1_avg_latency_ms']:.1f}** | **{ov['v2_avg_latency_ms']:.1f}** |",
            "",
            "## 12-Query Detailed Breakdown",
            "",
            "| ID | Document | Scenario | V1 Recall | V2 Recall | V1 Hit@5 | V2 Hit@5 | V1 Root Cause | V2 Breakthrough |",
            "| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :--- | :--- |",
        ]
    )
    for case in report["cases"]:
        v1 = case["v1"]
        v2 = case["v2"]
        lines.append(
            f"| {case['id']} | `{case['source_doc']}` | {case['scenario_type']} | "
            f"{v1['keyword_hit_rate']*100:.0f}% | {v2['keyword_hit_rate']*100:.0f}% | "
            f"{'PASS' if v1['hit_at_5'] else 'FAIL'} | {'PASS' if v2['hit_at_5'] else 'FAIL'} | "
            f"{case['v1_root_cause']} | {case['v2_breakthrough']} |"
        )
    return "\n".join(lines) + "\n"


async def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    if args.dry_run:
        comparisons = [_simulate_dry_run(case) for case in BENCHMARK_CASES]
        return summarize_results(comparisons, dry_run=True)

    dataset_ids = [d.strip() for d in args.v2_dataset_id.split(",") if d.strip()]
    async with httpx.AsyncClient(timeout=args.timeout) as client:
        comparisons: list[CaseComparison] = []
        for case in BENCHMARK_CASES:
            v1_res, v2_res = await asyncio.gather(
                query_v1(client, args.v1_url, args.v1_token, args.v1_kb_id, case),
                query_v2(client, args.v2_url, args.v2_api_key, dataset_ids, case, org_id=args.org_id),
            )
            comparisons.append(
                CaseComparison(
                    id=case.id,
                    source_doc=case.source_doc,
                    scenario_type=case.scenario_type,
                    question=case.question,
                    v1=v1_res,
                    v2=v2_res,
                    v1_root_cause=case.v1_root_cause,
                    v2_breakthrough=case.v2_breakthrough,
                )
            )
    return summarize_results(comparisons, dry_run=False)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run 12-query V1 vs V2 bank compliance benchmark.")
    parser.add_argument("--v1-url", default=os.getenv("V1_BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--v1-token", default=os.getenv("V1_JWT_TOKEN", ""))
    parser.add_argument("--v1-kb-id", type=int, default=int(os.getenv("V1_KB_ID", "1")))
    parser.add_argument("--v2-url", default=os.getenv("RAGFLOW_BASE_URL", "http://127.0.0.1:9380"))
    parser.add_argument("--v2-api-key", default=os.getenv("RAGFLOW_API_KEY", ""))
    parser.add_argument("--v2-dataset-id", default=os.getenv("RAGFLOW_DATASET_IDS", ""))
    parser.add_argument("--org-id", default="ORG_SH_001")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--output-dir", default="", help="Optional directory to write JSON and Markdown reports.")
    parser.add_argument("--dry-run", action="store_true", help="Run offline smoke simulation without live servers.")
    return parser


def main() -> None:
    args = build_arg_parser().parse_args()
    report = asyncio.run(run_benchmark(args))
    markdown = render_markdown_report(report)

    if args.output_dir:
        out_dir = Path(args.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        suffix = "_dry_run" if args.dry_run else ""
        md_path = out_dir / f"v1_vs_v2_bank_benchmark{suffix}.md"
        json_path = out_dir / f"v1_vs_v2_bank_benchmark{suffix}.json"
        md_path.write_text(markdown, encoding="utf-8")
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Saved Markdown report: {md_path}")
        print(f"Saved JSON report    : {json_path}")
    else:
        print(markdown)


if __name__ == "__main__":
    main()
