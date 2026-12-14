# 团队知识库 · 有出处的团队答案

仓库代号 `knowledge-agent`。给团队制度维护者用的本机知识库：上传制度与规范，提问时按权限检索并给出带原文引用的答案，经人工审核后发布；制度改版后，找出受影响的既有答案，逐条对照原文决定是否重写。

## 试用路径

首版提供 Windows 本机演示。可以使用 Git 克隆，也可以从 GitHub 选择 **Code → Download ZIP** 后解压。准备 Python 3.11–3.13、uv 和 Node.js 22，在 PowerShell 中进入含 `README.md` 的项目目录。

```powershell
uv sync --frozen
.venv\Scripts\python.exe -X utf8 -c "import tiktoken; print(tiktoken.get_encoding('cl100k_base').name)"
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
if (-not (Test-Path -LiteralPath '.env')) { Copy-Item -LiteralPath '.env.example' -Destination '.env' }
```

分词词表首次下载需要联网，看到 `cl100k_base` 即可继续。若下载超时，恢复网络后重跑该命令，再启动服务。

新复制的 `.env` 默认使用本机 Ollama 的 `qwen3:14b` 聊天模型。先安装并启动 Ollama，再下载聊天和向量模型。

```powershell
ollama pull qwen3:14b
ollama pull qwen3-embedding:0.6b
```

将向量配置填入 `.env`。两个 Key 是本机接口的占位值。切换供应商时，可在这里修改模型名、地址、密钥及聊天接口类型。

```dotenv
CHAT_BASE_URL=http://127.0.0.1:11434/v1
CHAT_API_KEY=ollama
CHAT_API_STYLE=chat_completions
CHAT_JSON_SCHEMA_ENABLED=true
MODEL=qwen3:14b
MODEL_TIMEOUT_SECONDS=300
MAX_RUN_SECONDS=600
EMBEDDING_BASE_URL=http://127.0.0.1:11434/v1
EMBEDDING_API_KEY=ollama
EMBEDDING_MODEL=qwen3-embedding:0.6b
EMBEDDING_DIMENSIONS=1024
```

```powershell
$env:ANSWER_REVIEW_REQUIRED = 'true'
$env:PROVIDER_QUOTA_ENABLED = 'false'
$env:MCP_ENABLED = 'false'
.\scripts\start.ps1 -Demo -RuntimeDir 'data/readme-demo' -Port 18082
'差旅报销申请须由直属主管批准。' | Set-Content -LiteralPath 'data/readme-demo/示例制度.txt' -Encoding utf8
```

以上环境变量用于当前 PowerShell 的演示服务。演示使用 SQLite 和 Celery 的 SQLite broker，聊天和向量仍由所配服务提供。

1. 打开 `http://127.0.0.1:18082/`，用 `data/readme-demo/admin-login.txt` 中的账号登录并创建知识库。
2. 上传 `data/readme-demo/示例制度.txt`，等资料变为「可用」。在「成员」里新建一位阅读者，密码至少 8 位。
3. 在另一个浏览器窗口使用阅读者账号登录。同一浏览器可用隐私窗口。勾选示例文件，选择「单轮 RAG（对照）」，提问「差旅报销申请需要谁批准？」
4. 在管理员窗口打开「待审核答案」，检查是否回答「直属主管批准」以及引用是否支持结论，再点击「通过并发布」。在阅读者窗口刷新，打开这条问答的「原文支持」，可核对摘录并下载原文。

普通用户可以从右上角「个人模型」配置公网 HTTPS 的 OpenAI 兼容 API，用于自己创建的知识库。服务商会收到问题和用于回答的原文片段。别人共享给你的知识库使用项目默认模型。 [个人模型用法](docs/guides/启动与日常使用.md#个人模型)

演示结束后用同一目录停止服务。

```powershell
.\scripts\stop.ps1 -RuntimeDir 'data/readme-demo'
```

### 功能与边界

- **能做**：PDF、DOCX、Markdown、TXT、CSV/TSV、JSON/JSONL、HTML/HTM、XLSX 按版本入库；向量与全文混合检索、重排、逐条论点与原文引用；按知识库分级权限；答案默认人工审核后发布；追问、运行进度、审阅记录。
- **不做**：扫描件 OCR、无边框 PDF 表格恢复、全网搜索、综述写作、公网多租户部署。

## 功能与流程

- 本机账号注册/登录，知识库管理员、编辑者、阅读者权限。
- PDF、DOCX、Markdown、TXT、CSV/TSV、JSON/JSONL、HTML/HTM、XLSX 按版本入库，冻结问答资料快照。
- 向量与全文混合检索、重排、逐条论点与原文引用；等待时显示处理进度。
- LangGraph 编排规划、取证、分析、核验和有限补查；默认审核通过后发布答案。
- 默认接入术语扩展、本人项目日志 MCP 和 Redis 模型共享配额；外部工具、操作审批与确认记忆按授权配置，另有本机受限代码修复任务扩展。

```text
注册/登录 → 选择知识库 → 上传与索引 → 固定资料快照
        → 规划/检索/重排 → 证据检查 → 分析/核验 → 审核发布 → 引用/追问
```

后端：Python、FastAPI、SQLAlchemy/Alembic、LangGraph、LlamaIndex。
存储与调度：PostgreSQL、Milvus、Redis、Celery。前端：Vue 3、TypeScript、Vite。

## 本机完整环境

需要 Python 3.11–3.13、uv、Node.js、Docker Desktop（Linux containers）。新环境根据 `.env.example` 配置本机 `.env`；已有配置保留。

```powershell
uv sync --frozen
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
.venv\Scripts\python.exe -X utf8 scripts\manage.py preflight
scripts\start.ps1
```

**首次使用先跑 `preflight`**：它只做本地探测——检查 `.env`、模型名、数据库连通、Milvus/Redis 端口、本地 BGE 文件、存储目录可写、任务后端取值，**不调用任何收费模型**。每一项失败都会给下一步动作，例如「启动 PostgreSQL（docker compose up -d db）后执行 migrate」。全部必需项通过再启动；标为 `warn` 的可选项（本地重排、未填 Key）不阻塞启动，只是对应能力不可用。

打开 [http://127.0.0.1:8000/](http://127.0.0.1:8000/)。使用 `data/admin-login.txt` 中的本机初始化账号，或在页面注册新账号，再创建知识库、上传材料并提问。停止：

```powershell
scripts\stop.ps1
```

完整 Agent 问答默认使用三路召回、本地 BGE 和子问句原文邻块选择。首次使用默认策略时，从仓库根目录准备独立的 CPU 推理环境和约 2.3 GB 模型。

```powershell
uv venv --python 3.11 tmp/rag-reranker-env
uv pip install --python tmp/rag-reranker-env/Scripts/python.exe -r evaluation/requirements-reranker.txt --extra-index-url https://download.pytorch.org/whl/cpu
.venv\Scripts\python.exe scripts/models/download_reranker.py
```

可以通过 `LOCAL_RERANKER_PYTHON`、`LOCAL_RERANKER_MODEL` 和 `LOCAL_RERANKER_DEVICE` 指向已有推理资源。使用 `RETRIEVAL_STRATEGY=legacy` 可切换到旧检索流程，改完后重启服务。启动脚本同时管理 API、Celery worker 和 beat。

## 制度检查与策略回放

在「扩展 → 制度演进工作台」中，可在发布预演查看费用上下限冲突及原文，在智能调度补全身份和地区，并对照快速路径与完整核验的历史结果。普通上传仍在索引成功后直接生效。需要发布前检查时请上传草案。

本轮升级包含数据库迁移 `0025`。Langfuse 上报、额外事实抽取调用和已审核答案缓存默认关闭。详见[演示、配置与适用范围](docs/guides/制度检查与策略回放.md)。

## 模型限流与任务恢复

默认开启共享配额（`PROVIDER_QUOTA_ENABLED=true`）。多个 Worker 使用相同的 Redis 地址、命名空间、模型服务地址和 API Key 时，共享冷却时间与并发额度。默认最多同时发出 4 个请求（`PROVIDER_MAX_INFLIGHT`）。收到 HTTP 429 后，同一冷却窗口内只将上限减半一次，最低为 1。冷却结束后，成功请求达到当前上限且至少有 2 次时，上限回升 1。

服务端给出有效的 `Retry-After` 时优先遵守。缺少该值时，系统按重试次数和共享限流记录计算指数退避，默认启用全抖动（`PROVIDER_FULL_JITTER=true`），本地计算的等待上限为 120 秒（`PROVIDER_BACKOFF_CAP_SECONDS`）。默认配置下，`token.sensenova.cn` 首次返回无等待提示的 429 时，会在 20 到 40 秒内随机等待。

证据检查、答案生成或核验遇到持续限流或熔断时，若还有尝试次数和时间预算，任务会保留阶段输入并延后入队，释放 Worker。恢复前重新核对访问权限、索引与引文，原任务的时间和 Token 预算继续生效。核验中断时可复用草稿。升级前建议先让在途任务结束，再同步更新 API 和 Worker，避免运行清单中的代码版本与实际版本不一致。

问答结束后，提问者可在有重试、恢复或明显等待的回答中展开「模型调用」，查看限流次数、等待时间、HTTP 重试成功次数及已知 Token 用量。阶段恢复次数和用量未知的重试会单独显示。

## 目录

| 路径 | 内容 |
| --- | --- |
| `backend/` | API、配置、数据库迁移、知识检索、问答和后台任务 |
| `frontend/` | 组件、API 客户端、运行逻辑、类型和样式 |
| `scripts/` | 启停、迁移、依赖检查和本地模型准备 |
| `deploy/`、`docker/` | Milvus 配置、API 容器与代码修复沙箱镜像 |

## 检查启动状态

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/health/live
Invoke-RestMethod http://127.0.0.1:8000/api/health/ready
```

演示服务使用端口 `18082`。入库或问答一直排队时，检查所用运行目录中的 `celery-error.log`、`beat-error.log` 和 `api-error.log`。完整环境使用 `data/`，按上方步骤启动的演示使用 `data/readme-demo/`。
