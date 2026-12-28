# 生产部署（Docker Compose）

仓库自带 `backend/Dockerfile`、`frontend/Dockerfile`、`frontend/nginx.conf` 与 `docker-compose.yml`，一条命令即可拉起 MySQL 8、Redis 8、Milvus 3.0（etcd + MinIO + standalone）、FastAPI 后端和 Nginx 前端。本机需要 Docker Engine 24+ 与 Docker Compose v2。

> 首次构建会拉取镜像并下载 pip/npm 依赖，Milvus/Milvus 镜像体积较大（数百 MB），首次启动 Milvus 健康检查约需 1–3 分钟。这些网络下载由你的机器执行，不在仓库里预置。

## 1. 启动

```bash
cp .env.example .env
# Windows PowerShell: Copy-Item .env.example .env
```

编辑 `.env`，**至少修改** `MYSQL_ROOT_PASSWORD`、`GEWU_DB_PASSWORD`、`JWT_SECRET`，需要 AI 对话和知识库时填 `AI_API_KEY`。

```bash
docker compose up -d --build
docker compose ps
```

首次启动由后端容器的入口命令自动建表并写入种子数据（都幂等）：

- 管理员：`admin / 123456`（王老师）
- 学生：`student / 123456`（张同学）

> 仅演示用，上线前请登录后修改密码。

### 构建知识库（首次必做，需要 AI_API_KEY）

Milvus 是空的，需要调用 embedding 服务构建一次索引：

```bash
docker compose exec backend python -m scripts.build_kb
# 查看结果
docker compose exec backend python -m scripts.milvus_probe
```

没有 `AI_API_KEY` 时 `/api/ai/*` 与 `/api/knowledge/*` 返回 503，其余业务不受影响（与本地开发一致）。

## 2. 访问与端口

| 服务 | 地址 | 说明 |
|---|---|---|
| 前端 | <http://localhost:3000> | Nginx 托管静态文件，`/api/`、`/media/` 反代到后端 |
| 后端健康检查 | <http://127.0.0.1:18000/hello> | 仅本机可访问 |
| Milvus WebUI | <http://127.0.0.1:9091> | 仅本机可访问 |
| MySQL | `127.0.0.1:3307` | 仅本机可访问，账号见 `.env` |
| Redis | `127.0.0.1:6380` | 仅本机可访问，未设密码 |
| Milvus gRPC | `127.0.0.1:19530` | 仅本机可访问 |

所有中间件端口都绑定在 `127.0.0.1`，只有前端端口 `GEWU_HTTP_PORT`（默认 3000）对外监听。对公网部署时在前面再套防火墙或 HTTPS 反代即可。

## 3. 环境变量说明

| 变量 | 默认值 | 说明 |
|---|---|---|
| `GEWU_HTTP_PORT` | `3000` | 前端对外端口 |
| `GEWU_BACKEND_PORT` | `18000` | 后端本机映射端口 |
| `GEWU_MYSQL_PORT` / `GEWU_REDIS_PORT` | `3307` / `6380` | MySQL / Redis 本机映射端口 |
| `GEWU_MILVUS_PORT` / `GEWU_MILVUS_WEBUI_PORT` | `19530` / `9091` | Milvus gRPC / WebUI 本机映射端口 |
| `MYSQL_ROOT_PASSWORD` | 无（必填） | MySQL root 密码，仅在首次初始化数据卷时生效 |
| `MYSQL_DATABASE` | `gewu` | 业务库名 |
| `GEWU_DB_USER` / `GEWU_DB_PASSWORD` | `gewu` / 无（必填） | 后端使用的数据库账号（与内置 MySQL 初始化时创建的一致） |
| `JWT_SECRET` | 无（必填） | JWT 签名密钥，请换成随机长字符串 |
| `AI_API_KEY` | 空 | 百炼 API Key；为空时 AI/知识库接口 503 |
| `AI_BASE_URL` / `AI_MODEL` | 百炼兼容地址 / `qwen-plus` | 模型配置 |
| `CORS_ORIGINS` | `http://localhost:3000,http://127.0.0.1:3000` | 允许的前端来源；同源走 Nginx 时用不到 |
| `GEWU_DB_HOST` / `GEWU_DB_PORT` | `mysql` / `3306` | 覆盖后端连接的数据库地址（见「改用外部中间件」） |
| `GEWU_REDIS_URL` | `redis://redis:6379/0` | 覆盖后端 Redis 地址；如需密码直接写进 URL（如 `redis://:pass@host:6379/0`） |
| `GEWU_MILVUS_URI` / `MILVUS_TOKEN` | `http://milvus:19530` / 空 | 覆盖 Milvus 地址与 token |

> 关于 Redis：`langgraph-checkpoint-redis` 依赖 RediSearch（`FT.CREATE`），因此需要 Redis 8+（官方 `redis:8` 镜像已内置 Redis Stack 模块）或 Redis Stack。仅用 Redis 7 普通版会在 AI 对话初始化 checkpoint 时报错。内置 Redis 未启用密码，只绑定 `127.0.0.1`；需要密码时请同时设置 `REDIS_URL`（`redis://:密码@redis:6379/0`，特殊字符需 URL 编码）并在 compose 的 redis 服务加 `--requirepass`。

其他后端配置（如 `AI_THREAD_TTL_SECONDS`、`KB_*`、`UPLOAD_MAX_MB`）沿用 `backend/.env.example` 的默认值，需要时在 `docker-compose.yml` 的 `backend.environment` 下补充即可。

## 4. 数据持久化

| 卷 | 内容 |
|---|---|
| `gewu-lab_mysql_data` | MySQL 数据 |
| `gewu-lab_redis_data` | Redis AOF（AI 会话 checkpoint） |
| `gewu-lab_etcd_data` / `gewu-lab_minio_data` / `gewu-lab_milvus_data` | Milvus 元数据与向量数据 |
| `gewu-lab_uploads_data` | 后端上传文件（映射到 `/app/backend/uploads`） |

## 5. 日常运维

```bash
docker compose ps                      # 状态与健康检查
docker compose logs -f backend         # 后端日志
docker compose logs -f milvus          # Milvus 日志
docker compose restart backend         # 重启单个服务
docker compose down                    # 停止并移除容器（数据卷保留）
docker compose up -d --build           # 更新代码后重新构建并启动
docker compose down -v                 # 危险：连数据卷一起删除，全部数据丢失
```

### 备份与恢复

数据库（在容器内导出，避免 PowerShell 重定向编码问题）：

```bash
docker compose exec mysql sh -c 'mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction --databases gewu > /tmp/gewu.sql'
docker compose cp mysql:/tmp/gewu.sql ./gewu-backup.sql
# 恢复
docker compose cp ./gewu-backup.sql mysql:/tmp/gewu.sql
docker compose exec mysql sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" < /tmp/gewu.sql'
```

上传文件：

```bash
docker compose cp backend:/app/backend/uploads ./uploads-backup
# 恢复
docker compose cp ./uploads-backup/. backend:/app/backend/uploads/
```

Milvus 知识库索引可以通过重新执行 `docker compose exec backend python -m scripts.build_kb` 重建，不必单独备份。

## 6. 改用外部中间件

如果不希望容器里跑 MySQL/Redis/Milvus，可在 `.env` 填写：

```dotenv
GEWU_DB_HOST=192.168.1.10
GEWU_DB_PORT=3306
GEWU_DB_USER=gewu
GEWU_DB_PASSWORD=...
GEWU_REDIS_URL=redis://:pass@192.168.1.10:6379/0
GEWU_MILVUS_URI=http://192.168.1.10:19530
MILVUS_TOKEN=...
```

然后编辑 `docker-compose.yml`：删除（或注释掉）`mysql`、`redis`、`etcd`、`minio`、`milvus-volume-init`、`milvus` 六个服务定义，并从 `backend.depends_on` 中删掉对应条目；再执行 `docker compose up -d --build`。外部 MySQL 需提前导入表结构（可先在本地建表后执行 `docker compose exec backend python -m scripts.init_db` 让后端自动建表，种子脚本也会幂等写入）。

## 7. 故障排查

| 现象 | 排查 |
|---|---|
| `docker compose up` 提示缺少必填变量 | 没有复制 `.env.example` 为 `.env`，或未填 `MYSQL_ROOT_PASSWORD` / `GEWU_DB_PASSWORD` / `JWT_SECRET` |
| 前端一直「加载中」/后端 502 | `docker compose ps` 看 backend 是否 healthy，`docker compose logs backend` 看数据库连接和启动报错 |
| backend 启动失败提示数据库连不上 | 确认 MySQL 容器 healthy；改过 `.env` 里的密码但沿用了旧数据卷时，密码不会自动更新，需要 `docker compose down -v` 重置（会删数据）或手动改库内密码 |
| Milvus 长时间 unhealthy | 首次启动较慢；至少预留 4GB 内存；`docker compose logs etcd minio milvus` 查看；确认 19530/9091 未被占用 |
| AI/知识库接口 503 | 检查 `AI_API_KEY` 是否填写；检查是否执行过 `docker compose exec backend python -m scripts.build_kb`；检查 Milvus 是否 healthy |
| AI 对话在 `/api/ai/chat/stream` 卡住或一次性返回 | 确认使用仓库的 `frontend/nginx.conf`（`proxy_buffering off`、`gzip off`、`proxy_read_timeout 3600s`） |
| Redis 报 `unknown command 'FT.CREATE'` / 模块错误 | 使用了 Redis 7 或更早版本；必须是 Redis 8+ 或 Redis Stack，参见上文 |
| 端口被占用 | 修改 `.env` 里对应的 `*_PORT` |
| 上传文件 413 | 修改 `frontend/nginx.conf` 的 `client_max_body_size`（当前 25m，后端默认上限 20MB） |

## 8. 安全提示

- `.env` 含密码，已在 `.gitignore` 中忽略，不要提交到仓库。
- 首次启动后立即修改 `admin` / `student` 的默认密码。
- 中间件端口只绑定 `127.0.0.1`；不要把它们直接暴露到公网。
- 对外提供服务时，建议在 Nginx 前增加 HTTPS/证书、访问日志与访问控制。
- 内置 Milvus/MinIO 无鉴权，仅适用于单机/内网部署；生产多租户场景请使用托管 Milvus 或开启鉴权并隔离网络。
