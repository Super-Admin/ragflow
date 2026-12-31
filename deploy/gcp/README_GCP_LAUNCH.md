# Google Cloud (GCP VM) & Colab Hybrid Launch Runbook — Project ②

本手册提供**商业银行合规知识库引擎（RAGFlow 二开 + 独立鉴权 FastMCP `:9386`）**的两套标准化启动方案：
- **Option A（推荐全栈部署）**：GCP Compute Engine VM（`e2-standard-4`，4 vCPU / 16GB+ RAM）一键拉起完整 RAGFlow + Compliance FastMCP 栈；
- **Option B（零云主机费用混合方案）**：Google Colab 免费 T4 GPU 运行 Ollama 对话/向量模型（经 Cloudflare Tunnel 暴露） + 本地 Docker 启动 RAGFlow + Compliance FastMCP。

---

## Service & Port Map（端口与服务映射）

| Service | Port | Purpose | Security Boundary |
| :--- | :---: | :--- | :--- |
| RAGFlow Web UI (Nginx) | `80` | 知识库管理、文档上传、模型提供商配置 | 仅对受信 IP 或 SSH 隧道开放 |
| RAGFlow REST API | `9380` | `/api/v1/retrieval`、`/api/v1/documents/ingest`、`/deprecate` | 需 Bearer API Key + `FINANCE_COMPLIANCE_ENABLED=1` |
| **Compliance FastMCP Server** | **`9386`** | `search_bank_compliance` (`/mcp` Streamable-HTTP, `/sse`, `/health`) | **强制内部 HMAC-SHA256 鉴权，严禁对公网裸奔** |

---

## Option A · GCP Compute Engine VM Full-Stack Launch（全栈云主机部署）

### 1. Create GCE VM via Cloud Shell（创建虚拟机）

推荐使用 `e2-standard-4`（4 vCPU / 16 GB RAM，100 GB PD-SSD，Ubuntu 22.04 或 24.04 LTS）：

```bash
gcloud compute instances create zhishi-ragflow-vm \
  --zone=asia-east1-b \
  --machine-type=e2-standard-4 \
  --image-family=ubuntu-2404-lts-amd64 \
  --image-project=ubuntu-os-cloud \
  --boot-disk-size=100GB \
  --boot-disk-type=pd-ssd \
  --tags=ragflow-server
```

> **Firewall / Zero-Public-Exposure Tip（安全推荐）**：
> 优先使用 IAP / SSH 端口转发访问 `80 / 9380 / 9386`，无需开放公网端口：
> ```bash
> gcloud compute ssh zhishi-ragflow-vm --zone=asia-east1-b -- \
>   -L 8080:127.0.0.1:80 -L 9380:127.0.0.1:9380 -L 9386:127.0.0.1:9386
> ```
> 如确需从固定 IP 直连，仅放行单 IP CIDR：
> ```bash
> gcloud compute firewall-rules create allow-ragflow-finance \
>   --allow=tcp:80,tcp:9380,tcp:9386 \
>   --source-ranges="<YOUR_PUBLIC_IP>/32" \
>   --target-tags=ragflow-server
> ```

### 2. Clone & Run Idempotent Bootstrap Script（SSH 登录并一键初始化）

```bash
gcloud compute ssh zhishi-ragflow-vm --zone=asia-east1-b

# On the VM:
git clone <YOUR_RAGFLOW_REPO_URL> ragflow && cd ragflow && git checkout uat
bash deploy/gcp/gcp_vm_bootstrap.sh --profile cpu
```

脚本会自动且幂等地完成：
1. 写入并持久化 `vm.max_map_count=262144`（Elasticsearch 必需）；
2. 检测并安装 Docker Engine 与 Docker Compose v2；
3. 自动生成权限为 `600` 的 `deploy/gcp/.env.finance`（通过 `openssl rand -hex 32` 随机生成 `FINANCE_INTERNAL_HMAC_SECRET`，**绝不硬编码密钥**）；
4. 通过 `docker/docker-compose.yml` + `deploy/gcp/docker-compose.finance.yml` 叠加启动全套服务并执行 `:9386/health` 与 `:9380` 健康检查。

### 3. Wire RAGFlow API Key & Dataset ID（配置 API Key 与知识库 ID）

1. 打开浏览器访问 `http://127.0.0.1:8080`（经 SSH 隧道）登录 RAGFlow，创建合规知识库并生成 API Key；
2. 将值填入 `deploy/gcp/.env.finance` 的 `RAGFLOW_API_KEY` 与 `RAGFLOW_DATASET_IDS`；
3. 重启 `compliance-mcp` 使配置生效：
   ```bash
   docker compose \
     --env-file docker/.env \
     --env-file deploy/gcp/.env.finance \
     -f docker/docker-compose.yml \
     -f deploy/gcp/docker-compose.finance.yml \
     up -d compliance-mcp
   ```

### 4. Cost Control & Idle Auto-Shutdown（闲置自动优雅停机）

一键安装 VM 机内空闲自动关机守卫（默认连续空闲 **120 分钟** 后自动优雅关机，支持 `--idle-minutes 45|90|120`；自动排除 127.0.0.1 健康检查与公网 401/404 爬虫，并在关机时保留 `restart: unless-stopped` 以便下次开机自动拉起 6 个容器）：

```bash
# 安装默认 120 分钟空闲自动关机（每 5 分钟巡检一次）
sudo bash deploy/gcp/install_idle_autoshutdown.sh --idle-minutes 120

# 查看干跑判定结果 / 日志
sudo /usr/local/bin/zhishi-idle-watchdog.sh --dry-run
tail -n 30 /var/log/zhishi-idle-watchdog.log

# 临时通宵跑实验（挂保活锁暂停自动关机）
touch /tmp/keep-alive
# 恢复自动关机
rm -f /tmp/keep-alive

# 如需手动停机（保留磁盘与数据）
gcloud compute instances stop zhishi-ragflow-vm --zone=us-central1-a
```

---

## Option B · Google Colab T4 GPU + Local Docker Hybrid Launch（免费 GPU + 本地 Docker 混合启动）

适合本地 Mac/PC 内存充足但无独立 NVIDIA GPU 的调试与评测场景：

### 1. Launch Colab GPU Model Server（启动 Colab T4 GPU 推理隧道）

1. 在 Google Colab 打开项目内的 [colab_gpu_api_server.ipynb](../../rag/colab_gpu_api_server.ipynb)，选择 **GPU 运行时（T4 15GB）**；
2. 依次执行 Cell 1–5：自动安装 Ollama + `cloudflared`，拉取并常驻预热 `qwen2.5:7b`（Chat）与 `bge-m3`（Embedding），生成免登录公网地址 `https://<random-id>.trycloudflare.com`；
3. 本地验证隧道连通性：
   ```bash
   curl -s https://<random-id>.trycloudflare.com/api/tags
   ```

### 2. Launch Local Docker Stack with Finance Overlay（本地叠加启动金融合规二开层）

```bash
# 1) 生成本地 .env.finance（不重复覆盖已有配置）
cat > deploy/gcp/.env.finance <<EOF
FINANCE_COMPLIANCE_ENABLED=1
FINANCE_INTERNAL_HMAC_SECRET=$(openssl rand -hex 32)
COMPLIANCE_MCP_PORT=9386
RAGFLOW_INTERNAL_BASE_URL=http://ragflow-cpu:9380
RAGFLOW_API_KEY=
RAGFLOW_DATASET_IDS=
EOF
chmod 600 deploy/gcp/.env.finance

# 2) 叠加启动本地 RAGFlow + compliance-mcp (:9386)
docker compose \
  --env-file docker/.env \
  --env-file deploy/gcp/.env.finance \
  -f docker/docker-compose.yml \
  -f deploy/gcp/docker-compose.finance.yml \
  --profile elasticsearch --profile cpu up -d
```

### 3. Configure Model Providers in Local RAGFlow UI（绑定 Colab GPU + 百炼 Rerank）

1. 访问本地 `http://127.0.0.1` -> **Model Providers -> Ollama**：
   - **Chat Model**: `qwen2.5:7b` | Base URL: `https://<random-id>.trycloudflare.com` | Max Tokens: `32768`
   - **Embedding Model**: `bge-m3` | Base URL: `https://<random-id>.trycloudflare.com` | Max Tokens: `8192`
2. 如需 **Stage 2 / Stage 3 精排**，在 Model Providers 中添加阿里云百炼 `gte-rerank` / `bge-rerank`（使用既有百炼 Rerank JSON 适配）。

---

## Verification & Evaluation Smoke Checklist（上线验收与评测命令）

```bash
# 1. Compliance MCP 健康检查（免鉴权返回 200）
curl -s http://127.0.0.1:9386/health

# 2. 未签名请求必须被 401 拦截
curl -i -X POST http://127.0.0.1:9386/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'

# 3. 离线验证全套评测与压测流水线 (--dry-run)
PYTHONPATH=. .venv/bin/python custom_finance/eval/v1_vs_v2_bank_benchmark.py --dry-run
PYTHONPATH=. .venv/bin/python custom_finance/eval/eval_ragas_ablation.py --dry-run
PYTHONPATH=. .venv/bin/python custom_finance/eval/concurrency_stress_20pdf.py --dry-run
```
