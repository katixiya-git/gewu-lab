# 格物 · Gewu Lab

实验室智能预约平台：学生用一句中文描述需求，AI 帮你查实验室、查空闲时段、查设备，把可预约的方案整理成一张**可点击确认的预约单**；管理员在后台管实验室、设备、预约审核与用户。

后端 FastAPI + MySQL + Redis + Milvus，对话编排用 LangGraph 的「意图路由 + 分支子图」工作流走 SSE 流式返回，知识库用 Milvus 的 dense + BM25 三路召回做 RAG 问答。

![对话页](docs/screenshots/chat.png)

## 它解决什么问题

高校实验室预约通常是这样：翻网页找实验室 → 看开放时间 → 翻设备清单 → 填一堆表单 → 撞上时间冲突再重来。格物把这套流程压成一句话：

> 「帮我把明天下午两点到四点的人工智能实验室订了，5 个人，需要带 GPU 的机器」

AI 走完后端真实校验（开放日、时长、人数上限、设备归属、时间重叠），确认可行就生成预约单卡片；用户点「确认预约」才真正入库，不确认则什么也不发生。

## 功能

| 角色 | 能做什么 |
|---|---|
| 学生 | 对话式预约（SSE 流式）、实验室浏览与详情、我的预约（取消 / 申请取消）、个人资料 |
| 管理员 | 预约审核（通过 / 驳回 / 冲突协调）、实验室管理、设备管理、用户管理、文件上传 |
| AI | 8 个工具：实验室查询、设备查询、空闲时段计算、我的预约、预约可行性校验、预约单生成、知识库检索 |
| 知识库 | Markdown 语料切块 → embedding → Milvus（dense 语义 + 正文 BM25 + 标题 BM25 三路召回，RRF 融合），回答预约规则、安全须知这类问题 |

## 技术栈

| 层 | 选型 |
|---|---|
| 后端 | Python 3.12、FastAPI 0.115、SQLAlchemy 2（async + aiomysql）、Pydantic v2 |
| 数据库 | MySQL 8 |
| 缓存 / 向量库 | Redis（LangGraph checkpoint）/ Milvus 3.0（dense 向量 + BM25 倒排，混合检索） |
| AI | LangGraph 1.2 + langchain-openai，模型走百炼 `qwen-plus`（OpenAI 兼容接口），对话走「意图路由 + 分支子图」的工作流，embedding 用 `text-embedding-v3`（1024 维） |
| 前端 | Vue 3 + Element Plus + Vue Router + Vite + axios |
| 鉴权 | JWT（bcrypt 存密码），前端路由按角色分流 |
| 测试 | pytest（127 passed / 7 skipped；设 `GEWU_TEST_MILVUS_URI` 后 134 passed）、`node scripts/check-sse.mjs`（SSE 解析器用例） |

## 架构

```
浏览器 (Vue 3)
   │  axios / fetch(SSE)
   ▼
FastAPI 路由层  app/api/routes
   │  鉴权 + 参数校验 + 统一 {code, message, data} 信封
   ▼
服务层  app/services
   ├── booking_service   预约规则与冲突判定
   ├── knowledge_service 语义检索
   └── ai_service        对话调度：跑图、转事件、兜底
          │
          ▼
     LangGraph 图  app/ai/graph.py
        用户消息 ──▶ router（判意图）
                      ├─ booking   ─▶ 预约子图（8 个工具）      ─▶ END
                      ├─ query     ─▶ 查询子图（5 个工具）      ─▶ END
                      ├─ knowledge ─▶ 规则问答子图（检索工具）  ─▶ END
                      └─ general   ─▶ 接待单节点（无工具）      ─▶ END
           │                         │
           ▼                         ▼
   MySQL(业务数据)          Redis(checkpoint 存档) + Milvus(dense + BM25 三路召回)
```

对话一轮的事件流（一条 SSE 长连接）：

```
user_message → route → token… → tool_call → tool → … → booking_card → token… → done
```

`route` 事件在第一个字之前到达，带 `intent` / `label` / `confidence`，前端可以据此显示「正在办理预约」这类标签（当前忽略也能正常工作）。

AI 只「出卡片」，不直接写库：真正的创建走用户点击后的 `POST /api/bookings`，复用服务层同一套校验。这样 AI 不越权，规则也只有一份。

## 目录结构

```
格物 · Gewu Lab/
├── backend/            FastAPI 服务
│   ├── app/            api / services / models / schemas / core / ai / knowledge
│   ├── tests/          pytest 用例
│   └── scripts/        建表、造数据、建知识库、冒烟脚本
├── frontend/           Vue 3 前端
│   └── src/            api / components / views / router / utils
├── docs/
│   ├── knowledge/      RAG 语料（9 篇 Markdown）
│   └── screenshots/    界面截图
└── LICENSE
```

AI 链路的代码集中在 `backend/app/ai/`（`state.py` 状态与意图、`router.py` 意图判定、`branches.py` 四条分支子图、`graph.py` 组图、`agent_tools.py` 工具外壳、`tools.py` 业务实现、`prompts.py` 提示词、`runtime.py` 存档）与 `backend/app/services/ai_service.py`，**每个文件顶部都有面向初学者的导读**，可以按 `backend/app/ai/__init__.py` 里给出的阅读顺序看。路由工作流的细节（四个意图、白名单、`route` 事件、代价与边界）见 `backend/README.md` 的「对话编排」一节。

## 快速开始

前置：Python 3.12、Node.js 22.18+ 或 24.12+、MySQL 8、Redis 8+（内置 RediSearch；或用 Redis Stack，LangGraph checkpoint 需要）、
Milvus 3.0（知识库向量库；已有实例则只改 `MILVUS_URI`，没有可直接用仓库根目录的 `docker compose up -d --build` 一键起，见[生产部署](#生产部署docker-compose)）。

### 后端

```powershell
cd backend
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env      # 改数据库、Redis、MILVUS_URI、AI_API_KEY

.venv\Scripts\python.exe -m scripts.init_db       # 建表（幂等）
.venv\Scripts\python.exe -m scripts.seed_users    # 种子账号
.venv\Scripts\python.exe -m scripts.seed_labs     # 实验室
.venv\Scripts\python.exe -m scripts.seed_devices  # 设备

uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

接口文档：<http://127.0.0.1:8000/docs>；健康检查：`GET /hello`。

种子里有两个账号（**仅本地演示用，上线务必改掉**）：

| 账号 | 密码 | 角色 |
|---|---|---|
| `admin` | `123456` | 管理员（王老师） |
| `student` | `123456` | 学生（张同学） |

### 前端

```powershell
cd frontend
npm install
npm run dev        # 默认 5173，/api 与 /media 已代理到 8000
```

### 知识库（可选，不配也能跑业务）

```powershell
cd backend
.\.venv\Scripts\python.exe -m scripts.milvus_probe             # 先确认 Milvus 连得上、集合在不在
.\.venv\Scripts\python.exe -m scripts.build_kb --dry-run       # 只看切块，不联网
.\.venv\Scripts\python.exe -m scripts.build_kb                 # 建集合（需要 AI_API_KEY）
.\.venv\Scripts\python.exe -m scripts.kb_smoke                 # 冒烟：三路命中 + 延迟
.\.venv\Scripts\python.exe -m scripts.kb_eval                  # 单路 vs 融合的命中率对比
```

没有 `AI_API_KEY` 时，`/api/ai/*` 与 `/api/knowledge/*` 会直接返回 503，其余功能不受影响；
Milvus 连不上时只有知识库相关接口返回 503，业务接口照常。

完整的配置项说明见 [backend/README.md](backend/README.md)。

## 生产部署（Docker Compose）

仓库自带 `backend/Dockerfile`、`frontend/Dockerfile`、`frontend/nginx.conf`、`docker-compose.yml` 与 `.env.example`；一条命令拉起 MySQL 8、Redis 8、Milvus 3.0（etcd + MinIO + standalone）、后端与 Nginx 前端：

```bash
cp .env.example .env    # Windows PowerShell: Copy-Item .env.example .env
# 编辑 .env：修改数据库/JWT 密码，填 AI_API_KEY（AI 对话与知识库需要）
docker compose up -d --build
docker compose exec backend python -m scripts.build_kb   # 首次构建知识库（需要 AI_API_KEY，联网调用 embedding）
```

- 访问 <http://localhost:3000>，默认账号 `admin / 123456`、`student / 123456`（上线前请修改）。
- 健康检查：`curl http://127.0.0.1:18000/hello`；Milvus WebUI：<http://127.0.0.1:9091>。
- 中间件端口只绑定 `127.0.0.1`（MySQL 3307、Redis 6380、Milvus 19530、后端 18000），只有前端 3000 对外。
- 完整说明（环境变量、持久化卷、备份恢复、改用外部 MySQL/Redis/Milvus、故障排查）见 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)。

## 测试

```powershell
cd backend
.\.venv\Scripts\python.exe -m pytest                          # 127 passed / 7 skipped
cd ..\frontend
node scripts/check-sse.mjs                                    # SSE 解析器 7 组用例
npm run build                                                 # 构建校验
```

跳过的 7 个用例会动真实 Milvus（建临时集合、写入、删除）：设置 `GEWU_TEST_MILVUS_URI=http://<host>:19530` 后即可运行，
跑完为 134 passed。

## 截图

| 对话与预约 | 预约审核 |
|---|---|
| ![对话](docs/screenshots/chat-stream.png) | ![审核](docs/screenshots/admin-reviews.png) |

| 实验室列表 | 预约表单 |
|---|---|
| ![实验室](docs/screenshots/labs-list.png) | ![预约表单](docs/screenshots/booking-dialog.png) |

更多截图在 `docs/screenshots/`。

## 已知限制

- 登录没有限流与验证码；JWT 只做了签名校验，没做主动失效名单。
- 取消预约需在开始前 12 小时，规则写在服务层；不同学校口径不同，需要按需改。
- 知识库是三路召回（语义 + 正文 BM25 + 标题 BM25）后 RRF 融合，不做 rerank 精排；表格类语料切块仍偏粗。
- RRF 融合分是「名次分」，不能跨查询比较，因此 `KB_MIN_SIMILARITY` 只作用于语义路（余弦），融合结果是相对排序。
- 对话上下文按 `thread_id` 存 Redis，不会自动过期（`AI_THREAD_TTL_SECONDS` 目前未生效），清理需手工删 `gewu:ai:*`。
- `recursion_limit=12`：一轮对话最多约 5 轮「查数据 → 再思考」，超了会中断并提示重试。

## License

[MIT](LICENSE)
