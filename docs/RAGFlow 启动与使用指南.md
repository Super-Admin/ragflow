---
title: RAGFlow 启动与使用指南
date: 2026-05-29
source: https://github.com/infiniflow/ragflow
scope: RAGFlow 安装部署、启动命令、日常使用
tags:
  - RAG
  - RAGFlow
  - Docker
  - 部署指南
---

# RAGFlow 启动与使用指南

## 一、环境要求

| 项目 | 要求 |
|------|------|
| Docker | >= 24.0.0 |
| Docker Compose | >= v2.26.1 |
| CPU | >= 4 核 |
| RAM | >= 16 GB |
| 磁盘 | >= 50 GB |
| 平台 | x86 (macOS/Linux 均可) |

## 二、项目路径

```
/Users/coruscate/AiTool/ragflow/
```

## 三、启动命令

### 3.1 首次启动（完整部署）

```bash
cd /Users/coruscate/AiTool/ragflow/docker
docker compose -f docker-compose.yml up -d
```

启动的服务：

| 服务 | 容器名 | 端口 | 用途 |
|------|--------|------|------|
| ragflow-server | docker-ragflow-cpu-1 | 80, 9380 | 前端 UI + API |
| MySQL | docker-mysql-1 | 3306 | 主数据库 |
| Elasticsearch | docker-es01-1 | 1200 | 全文+向量检索 |
| Redis | docker-redis-1 | 6379 | 缓存+任务队列 |
| MinIO | docker-minio-1 | 9000/9001 | 对象存储 |

### 3.2 日常启动/停止

```bash
# 启动
cd /Users/coruscate/AiTool/ragflow/docker
docker compose up -d

# 停止
docker compose down

# 重启
docker compose restart

# 重启单个服务
docker compose restart ragflow-cpu
```

### 3.3 查看状态与日志

```bash
# 查看容器状态
docker ps --filter "name=docker-"

# 查看日志
docker logs -f docker-ragflow-cpu-1

# 查看最近 50 行日志
docker logs --tail 50 docker-ragflow-cpu-1
```

### 3.4 完全重置（清除数据）

```bash
cd /Users/coruscate/AiTool/ragflow/docker
docker compose down -v   # -v 同时删除数据卷
docker compose up -d
```

## 四、访问地址

| 用途 | 地址 |
|------|------|
| **Web UI** | http://localhost:80 |
| **API** | http://localhost:9380/api/v1/ |
| **Admin** | http://localhost:9381 |
| **MinIO Console** | http://localhost:9001 |
| **Elasticsearch** | http://localhost:1200 |

> ⚠️ Web UI 使用 **80 端口**，不是 9380。9380 是后端 API 端口。

## 五、关键配置文件

| 文件 | 路径 | 作用 |
|------|------|------|
| 环境变量 | `docker/.env` | 端口、密码、GPU、文档引擎 |
| 服务配置 | `docker/service_conf.yaml.template` | 后端服务连接配置 |
| Python 依赖 | `pyproject.toml` | 后端依赖管理 |
| 前端依赖 | `web/package.json` | 前端依赖管理 |

### 5.1 切换文档引擎

在 `docker/.env` 中修改：

```bash
DOC_ENGINE=elasticsearch   # 默认
DOC_ENGINE=infinity        # 自研向量数据库
```

修改后需重建：
```bash
docker compose down -v
docker compose up -d
```

### 5.2 启用 GPU 加速

在 `docker/.env` 中添加：
```bash
DEVICE=gpu
```

### 5.3 macOS 特殊配置

在 `docker/.env` 中取消注释：
```bash
MACOS=1
```

## 六、本地开发环境（非 Docker）

### 6.1 后端

```bash
cd /Users/coruscate/AiTool/ragflow

# 安装依赖
uv sync --python 3.13 --all-extras
uv run python3 download_deps.py
pre-commit install

# 启动依赖服务（MySQL、ES、Redis、MinIO）
docker compose -f docker/docker-compose-base.yml up -d

# 运行后端
source .venv/bin/activate
export PYTHONPATH=$(pwd)
bash docker/launch_backend_service.sh
```

### 6.2 前端

```bash
cd /Users/coruscate/AiTool/ragflow/web
npm install
npm run dev     # 开发服务器 http://localhost:8000
npm run build   # 生产构建
npm run lint    # ESLint 检查
```

## 七、测试命令

```bash
# Python 测试
cd /Users/coruscate/AiTool/ragflow
uv run pytest

# 运行单个测试文件
uv run pytest test/test_api.py

# 前端测试
cd web
npm run test

# Lint
ruff check
ruff format
```

## 八、LLM 配置

RAGFlow 支持 20+ LLM 提供商：

| 提供商 | 说明 |
|--------|------|
| DeepSeek | 国产大模型 |
| OpenAI | GPT 系列 |
| Claude | Anthropic |
| Gemini | Google |
| 通义千问 | 阿里 |
| Ollama | 本地部署 |

在 Web UI 的 **模型管理** 中配置 API Key。

## 九、Docker 镜像管理

```bash
# 查看已下载镜像
docker images | grep -E "ragflow|mysql|redis|elasticsearch|minio"

# 拉取最新镜像
docker pull infiniflow/ragflow:latest

# 使用 nightly 版本
# 在 docker/.env 中修改：
# RAGFLOW_IMAGE=infiniflow/ragflow:nightly

# 本地构建镜像
docker build --platform linux/amd64 -f Dockerfile -t infiniflow/ragflow:nightly .
```

## 十、常见问题

### Q: 访问 localhost:9380 返回 404？
A: Web UI 在 **80 端口**，不是 9380。访问 http://localhost:80

### Q: macOS 上 vm.max_map_count 报错？
A: macOS 不需要设置此参数，忽略即可。

### Q: 容器启动失败？
A: 检查端口占用和资源限制：
```bash
docker ps -a
docker logs docker-ragflow-cpu-1
```
