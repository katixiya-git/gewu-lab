# 格物后端（FastAPI）

格物 · 实验室智能预约平台的后端服务，负责预约业务、LangGraph 对话编排与 Milvus 混合检索。

当前状态：账号、实验室、设备、预约、文件上传、知识库检索（Milvus 三路召回）与 AI 对话
（LangGraph 路由工作流 + SSE）均已实现，
`pytest` 127 passed / 7 skipped（跳过的是需要 `GEWU_TEST_MILVUS_URI` 的真实 Milvus 集成用例，
设置该环境变量后为 134 passed）。

## 目录

```
backend/
├── app/                 # 应用代码（api / services / models / schemas / core / ai / knowledge）
├── tests/               # pytest 用例（pytest.ini 里 asyncio_mode = auto）
├── scripts/             # 运维 / 数据脚本（建表、造数据、建知识库、冒烟）
├── uploads/             # 上传文件（已忽略；public/ 走 /media，private/ 走鉴权下载）
├── .env.example         # 环境变量模板
├── requirements.txt     # 运行依赖
├── requirements-dev.txt # 开发依赖
└── .venv/               # 虚拟环境（已创建，不入库）
```

## 环境

- Python 3.12.9
- 虚拟环境已创建：`backend/.venv`

## 安装依赖

在 `backend` 目录下执行：

```powershell
# 激活虚拟环境
.venv\Scripts\Activate.ps1

# 一次装齐（版本已锁定在 requirements.txt）
python -m pip install -r requirements.txt
```

已为本项目 venv 配置阿里云镜像（`.venv/pip.ini`，`global.index-url = https://mirrors.aliyun.com/pypi/simple/`、超时 60s），装包会自动走镜像。

`requirements.txt` 分三块锁定：Web 基础（fastapi 0.115.13、uvicorn 0.34.0、SQLAlchemy 2.0.41、
PyMySQL 1.1.1、aiomysql 0.3.2、pydantic-settings 2.7.1、bcrypt 4.2.1、PyJWT 2.10.1）、
知识库（pymilvus 3.0.4、redis 6.4.0、openai 1.109.1）、AI 编排（langchain 1.5.0、langgraph 1.2.21、
langgraph-checkpoint-redis 0.6.0 等）。

如果连 MySQL 8 时报 `cryptography is required`，再补：`python -m pip install cryptography`。

开发工具（pytest 等）在 `requirements-dev.txt` 里，按需安装。

## 配置

```powershell
Copy-Item .env.example .env
```

然后按需修改 `.env`：数据库连接、Redis 地址、模型 Key。`.env` 已被忽略，不要提交。

### AI 与 Redis 配置

AI 对话用百炼 qwen（OpenAI 兼容接口），会话状态（LangGraph checkpoint）存 Redis：

| 变量 | 默认 | 说明 |
|---|---|---|
| `AI_ENABLED` | `true` | 关闭后 `/api/ai/*` 返回 503，便于无 Key 环境跑业务测试 |
| `AI_BASE_URL` | 百炼 compatible-mode 地址 | OpenAI 兼容接口根地址 |
| `AI_API_KEY` | 空 | 百炼 API Key；留空时 `ai_ready=false` |
| `AI_MODEL` | `qwen-plus` | 对话模型 |
| `AI_TEMPERATURE` | `0.2` | 工具调用场景建议低温 |
| `AI_TIMEOUT_SECONDS` | `60` | 单次模型请求超时 |
| `AI_MAX_HISTORY_MESSAGES` | `20` | 预留项：历史由 checkpoint 保管，当前代码未读取此值 |
| `REDIS_URL` | `redis://127.0.0.1:6379/0` | Redis 地址；现在只用来存 AI 会话状态，普通 Redis 即可 |
| `REDIS_PASSWORD` | 空 | 未设密码留空；设了密码会先 AUTH |
| `AI_THREAD_TTL_SECONDS` | `86400` | 预留项：未传给 checkpointer，会话存档不会自动过期，清理需手工删 `gewu:ai:*` |
| `AI_CHECKPOINT_PREFIX` | `gewu:ai` | checkpoint key 前缀 |

### 文件上传配置

| 变量 | 默认 | 说明 |
|---|---|---|
| `UPLOAD_DIR` | `uploads` | 上传根目录，相对启动目录（`backend/`）；`public/` 由 `/media` 静态托管，`private/` 走 `/api/files/{id}/download` 鉴权 |
| `UPLOAD_MAX_MB` | `20` | 单文件大小上限（MB），超出直接 400 |

落盘规则见 `app/core/storage.py`：后缀白名单 + 文件头魔数双校验，文件名一律 uuid
（原始文件名只入库供下载回显），避免路径穿越与重名覆盖。`uploads/` 不入库。

## 启动

首次运行前先建表并造一批种子数据（都是幂等脚本，可重复跑）：

```powershell
.venv\Scripts\python.exe -m scripts.init_db      # 建表
.venv\Scripts\python.exe -m scripts.seed_users    # 管理员/学生账号
.venv\Scripts\python.exe -m scripts.seed_labs     # 实验室
.venv\Scripts\python.exe -m scripts.seed_devices  # 设备
```

然后起服务（启动时用 `SELECT 1` 做连库自检，连不上进程直接退出）：

```powershell
.venv\Scripts\Activate.ps1
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

接口文档在 `http://127.0.0.1:8000/docs`，健康检查 `GET /hello`（不连库、不需要登录）。

## 对话编排（LangGraph 路由工作流）

一轮对话先判意图，再交给对应的分支子图去处理：

```
用户消息 ──▶ router（结构化判定）──┬─ booking  ─▶ 预约子图 ──▶ END
                              ├─ query    ─▶ 查询子图 ──▶ END
                              ├─ knowledge ─▶ 规则问答子图 ─▶ END
                              └─ general  ─▶ 接待单节点 ──▶ END
```

| 意图 | 标签 | 工具白名单 | 典型问法 |
|---|---|---|---|
| `booking` | 办理预约 | 全部 8 个工具（含 `propose_booking`、`search_knowledge`） | 「帮我约明天两点到四点」 |
| `query` | 查询数据 | `list_labs` `get_lab` `list_devices` `find_free_slots` `list_my_bookings` | 「有哪些实验室」「周三下午有空吗」 |
| `knowledge` | 规则问答 | 只有 `search_knowledge` | 「预约要提前多久」「临时取消会违约吗」 |
| `general` | 通用对话 | 无工具 | 「你好」「你能做什么」 |

要点：

- **判定**：用同一个模型 `with_structured_output(RouteDecision)` 输出
  `{intent, confidence, reason}`，输入是最近 6 条历史 + 本轮这句话；
  `reason` 只进日志，不进事件。置信度低于 `0.55` 直接退回 `general` 追问——
  宁可多问一句，也不要在错的工具集里硬答。
- **兜底**：模型超时、返回非法结构、甚至整段路由都挂掉，都只降级到 `general`，
  不会连带整轮对话失败（`tests/test_ai_router.py` 守这条）。
- **分支是子图**：每条分支自己的「提示词 + 工具白名单 + 小 ReAct 循环」，
  子图编译时**不挂 checkpointer**——checkpointer 只有父图挂一个，
  否则同一轮会被写两遍；分支产出的消息靠 `add_messages` 并回父状态。
- **白名单是真的白名单**：`model.bind_tools()` 只给该分支的工具，
  所以查询分支的模型根本看不到 `propose_booking`，不是靠提示词劝它别用
  （`tests/test_ai_graph.py` 逐个分支断言过）。

流式事件在 `user_message` 之后、第一个 `token` 之前多了一个 `route`：

```
event: route
data: {"type": "route", "intent": "booking", "label": "办理预约", "confidence": 0.95, "seq": 2}
```

前端目前忽略这个事件（不加也能正常跑），需要显示「正在办理预约」之类的标签时
直接用 `intent` / `label`。`POST /api/ai/chat`（非流式）在响应的 `data.route`
里给出同样的三项。

```powershell
.\.venv\Scripts\python.exe -m scripts.agent_smoke   # 7 句典型话术，打印判定与回答
```

代价与边界：每轮多一次模型调用（约 +0.3~0.6s），换来的是每分支提示词更短、
工具更少、判错时也有兜底；路由只看单轮 + 6 条历史，不做跨轮计划
（「先给我查查周三，再订」会先答查询，下一轮再进预约），一句话同时跨两类时
按 `booking` 优先。

## 知识库检索（Milvus + 混合检索）

`docs/knowledge/` 下的 Markdown 语料被切成 500 字左右的块，用百炼 `text-embedding-v3`
生成 1024 维向量，连同原文一起写进 Milvus 集合 `gewu_kb`。检索走**三路召回 + RRF 融合**：

| 路 | 字段 | 索引 / 度量 | 负责什么 |
|---|---|---|---|
| 语义 | `dense`（FLOAT_VECTOR, 1024） | HNSW + COSINE | 「意思相近」，口语化提问、同义改写 |
| 正文关键词 | `sparse_content`（SPARSE_FLOAT_VECTOR） | SPARSE_INVERTED_INDEX + BM25 | 条款编号、型号、专有名词这类必须字面对上的内容 |
| 标题/章节 | `sparse_title`（SPARSE_FLOAT_VECTOR） | SPARSE_INVERTED_INDEX + BM25 | 问题直接命中章节名（如「取消与违约」） |

两个稀疏向量**不由代码手写**：`content` 与 `title_text` 字段开了分词器
（`analyzer_params={"type": "chinese"}`），并各挂一个 BM25 `Function`，Milvus 3
在写入时自动生成稀疏向量、在检索时用同一套分词算 BM25 分——查询侧直接传原始文本即可。

三路各取 `KB_RECALL_K`（默认 20）条候选，再由 `app/knowledge/fusion.py` 做 RRF：

```
score(d) = Σ_route 1 / (KB_RRF_K + rank_route(d))        # KB_RRF_K 默认 60
similarity = min(1, score / (启用路数 / (KB_RRF_K + 1)))  # 归一化到 (0, 1]
```

融合放在应用层而不是用 Milvus 的 `hybrid_search`，是为了拿到「每一路的原始分」和
「这块被哪几路召回」（响应里的 `score` / `routes`），排障和演示都用得上，融合逻辑
也能在没有 Milvus 的环境里单测。单路挂掉只降级跳过该路，三路全挂才报 503。

```bash
cd backend
.\.venv\Scripts\python.exe -m scripts.milvus_probe             # 先确认连得上、集合在不在
.\.venv\Scripts\python.exe -m scripts.build_kb --dry-run       # 只看切块结果，不联网
.\.venv\Scripts\python.exe -m scripts.build_kb                 # 全量重建集合
.\.venv\Scripts\python.exe -m scripts.build_kb --keep          # 增量覆盖写（语料只增不改时）
.\.venv\Scripts\python.exe -m scripts.kb_smoke                 # 5 个固定问题 + 三路命中 + 延迟
.\.venv\Scripts\python.exe -m scripts.kb_eval                  # 单路 vs 融合的 top1/top3/MRR 对比
```

配置（`.env`，前两项指向你的 Milvus）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `MILVUS_URI` | `http://127.0.0.1:19530` | Milvus 地址；自建 standalone 形如 `http://192.168.150.102:19530` |
| `MILVUS_TOKEN` | 空 | 无鉴权留空；Zilliz Cloud/启用了鉴权的实例填 `user:password` 或 API Key |
| `KB_COLLECTION` | `gewu_kb` | 集合名；改维度或改 analyzer 后要换名或先删集合 |
| `KB_RECALL_K` | `20` | 每路召回多少条候选进融合 |
| `KB_RRF_K` | `60` | RRF 平滑常数，论文与 Elasticsearch 的默认值 |
| `KB_BM25_K1` / `KB_BM25_B` | `1.2` / `0.75` | BM25 词频饱和与长度惩罚，改了要重建索引 |
| `KB_ANALYZER` | `chinese` | Milvus 内置分词器类型，中文必须用 `chinese` |
| `KB_TOP_K` | `5` | 融合后默认返回条数（请求里的 `topK` 优先） |
| `KB_MIN_SIMILARITY` | `0.20` | 只过滤语义路；BM25 分不可跨查询比较，不能套同一阈值 |

接口：

- `POST /api/knowledge/search`，body `{"query": "...", "topK": 3}`，返回
  `{docId, docTitle, section, content, similarity, score, routes}` 列表（需登录）。
- 未建库/集合为空 → 503（先跑 `scripts.build_kb`）；向量化失败 → 502；
  Milvus 不可达或三路全挂 → 503。

测试：存储层、融合逻辑、服务与路由都有假实现单测（不需要 Milvus）；真机集成用例
需要设 `GEWU_TEST_MILVUS_URI`（会建/删 `gewu_test` 集合，别指向生产集合名）。

已知限制：语料只有 8 篇、`kb_eval` 只能验证「没退步」；RRF 的 `score` 不可跨查询比较，
所以 `similarity` 是归一化后的相对分，不等于余弦相似度；没有接精排模型（rerank 需要
Milvus 侧出网调外部 API，当前部署不满足）。

## 约定

- 不提交 `.venv/`、`.env`、`uploads/`、`data/`、`logs/`；
- 数据库变更走 `docs/` 下的 SQL 脚本，不手改线上表；
- 代码风格用 ruff（配置待补）。
