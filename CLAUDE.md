# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

RAGFlow is an open-source RAG (Retrieval-Augmented Generation) engine based on deep document understanding. It's a full-stack application with:

- Python backend (Flask-based API server)
- React/TypeScript frontend (built with vitejs)
- Microservices architecture with Docker deployment
- Multiple data stores (MySQL, Elasticsearch/Infinity, Redis, MinIO)

## Quick Start (Installation & Usage)

### Prerequisites

- Docker >= 24.0.0 & Docker Compose >= v2.26.1
- CPU >= 4 核, RAM >= 16 GB, 磁盘 >= 50 GB
- 仅支持 x86 平台

### Docker Deployment (推荐)

```bash
# 1. 克隆仓库
git clone https://github.com/infiniflow/ragflow.git
cd ragflow

# 2. 设置系统参数
sudo sysctl -w vm.max_map_count=262144

# 3. 启动服务
cd docker
docker compose -f docker-compose.yml up -d

# 4. 访问
# Web UI: http://localhost:9380
# API: http://localhost:9380/api/v1/
```

### 本地开发环境

```bash
# 安装 Python 依赖
uv sync --python 3.13 --all-extras
uv run python3 download_deps.py
pre-commit install

# 启动依赖服务
docker compose -f docker/docker-compose-base.yml up -d

# 运行后端
source .venv/bin/activate
export PYTHONPATH=$(pwd)
bash docker/launch_backend_service.sh

# 运行前端
cd web
npm install
npm run dev  # 开发服务器 http://localhost:8000
```

## Architecture

### Backend (`/api/`)

- **Main Server**: `api/ragflow_server.py` - Flask application entry point
- **Apps**: Modular Flask blueprints in `api/apps/` for different functionalities:
  - `kb_app.py` - Knowledge base management
  - `dialog_app.py` - Chat/conversation handling
  - `document_app.py` - Document processing
  - `canvas_app.py` - Agent workflow canvas
  - `file_app.py` - File upload/management
- **Services**: Business logic in `api/db/services/`
- **Models**: Database models in `api/db/db_models.py`

### Core Processing (`/rag/`)

- **Document Processing**: `deepdoc/` - PDF parsing, OCR, layout analysis
- **LLM Integration**: `rag/llm/` - Model abstractions for chat, embedding, reranking
- **RAG Pipeline**: `rag/flow/` - Chunking, parsing, tokenization
- **Graph RAG**: `rag/graphrag/` - Knowledge graph construction and querying

### Agent System (`/agent/`)

- **Components**: Modular workflow components (LLM, retrieval, categorize, etc.)
- **Templates**: Pre-built agent workflows in `agent/templates/`
- **Tools**: External API integrations (Tavily, Wikipedia, SQL execution, etc.)

### Frontend (`/web/`)

- React/TypeScript with vitejs framework
- shadcn/ui components
- State management with Zustand
- Tailwind CSS for styling

## Key Configuration Files

| 配置文件 | 作用 |
|----------|------|
| `docker/.env` | 端口、密码、GPU 设置 |
| `docker/service_conf.yaml.template` | 后端服务配置 |
| `pyproject.toml` | Python dependencies and project configuration |
| `web/package.json` | Frontend dependencies and scripts |

## Common Development Commands

### Backend Development

```bash
# Install Python dependencies
uv sync --python 3.13 --all-extras
uv run python3 download_deps.py
pre-commit install

# Start dependent services
docker compose -f docker/docker-compose-base.yml up -d

# Run backend (requires services to be running)
source .venv/bin/activate
export PYTHONPATH=$(pwd)
bash docker/launch_backend_service.sh

# Run tests
uv run pytest

# Linting
ruff check
ruff format
```

### Frontend Development

```bash
cd web
npm install
npm run dev        # Development server
npm run build      # Production build
npm run lint       # ESLint
npm run test       # Jest tests
```

### Docker Development

```bash
# Full stack with Docker
cd docker
docker compose -f docker-compose.yml up -d

# Check server status
docker logs -f ragflow-server

# Rebuild images
docker build --platform linux/amd64 -f Dockerfile -t infiniflow/ragflow:nightly .
```

## Testing

- **Python**: pytest with markers (p1/p2/p3 priority levels)
- **Frontend**: Jest with React Testing Library
- **API Tests**: HTTP API and SDK tests in `test/` and `sdk/python/test/`

## Database Engines

RAGFlow supports switching between Elasticsearch (default) and Infinity:

- Set `DOC_ENGINE=infinity` in `docker/.env` to use Infinity
- Requires container restart: `docker compose down -v && docker compose up -d`

## Development Environment Requirements

- Python 3.10-3.13
- Node.js >=18.20.4
- Docker & Docker Compose
- uv package manager
- 16GB+ RAM, 50GB+ disk space

## Key Code Patterns

### Document Processing Pipeline

```python
# rag/svr/task_executor.py - 核心工厂模式
FACTORY = {
    "general": naive,           # 通用文档
    "paper": paper,             # 论文
    "book": book,               # 书籍
    "presentation": presentation, # 演示文稿
    "manual": manual,           # 手册
    "laws": laws,               # 法律文档
    "qa": qa,                   # 问答对
    "table": table,             # 表格
    "resume": resume,           # 简历
    "picture": picture,         # 图片
    "one": one,                 # 单文档
    "audio": audio,             # 音频
    "email": email,             # 邮件
    "tag": tag,                 # 标签
}
```

### Hybrid Search Implementation

```python
# rag/nlp/search.py - 检索引擎
class Dealer:
    def __init__(self, dataStore: DocStoreConnection):
        self.qryr = query.FulltextQueryer()  # BM25 全文检索
        self.dataStore = dataStore            # 向量存储

    async def get_vector(self, txt, emb_mdl, topk=10, similarity=0.1):
        # 向量检索
        qv, _ = await thread_pool_exec(emb_mdl.encode_queries, txt)
        return MatchDenseExpr(vector_column_name, embedding_data, ...)
```

## Research Notes

RAGFlow 的核心优势在于：
1. **深度文档理解** — 不只是提取文本，而是理解结构
2. **多路召回融合** — 向量 + 关键词 + 深层交互
3. **可解释性** — 分块可视化、引用追溯
4. **Agent 融合** — RAG 不是终点，而是 Agent 的能力之一

## Behavioral Guidelines

1. Think before acting. Read existing files before writing code.
2. Be concise in output but thorough in reasoning.
3. Prefer editing over rewriting whole files.
4. Do not re-read files you have already read.
5. Test your code before declaring done.
6. No sycophantic openers or closing fluff.
7. Keep solutions simple and direct.
8. User instructions always override this file.
