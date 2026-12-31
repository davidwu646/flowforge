# FlowForge 生产部署指南

## 前置要求

- 使用 `config.profiles.PROD_PROFILE` 或 `FLOWFORGE_PROFILE=prod`，启动前调用 `AppSettings.validate()`，存在任何问题即中止发布。
- 所有密码和密钥由外部环境变量或密钥管理器注入，禁止写入镜像、仓库或 Compose 文件。
- 至少设置 `POSTGRES_PASSWORD`、`REDIS_PASSWORD`、`FLOWFORGE_SECRET_KEY`（≥32 字符）和 `FLOWFORGE_API_KEY`。

## 配置项

| 环境变量 | AppSettings 字段 | 默认值 | 生产建议 |
| --- | --- | --- | --- |
| `FLOWFORGE_PROFILE` | `profile` | `dev` | 必须为 `prod` |
| `FLOWFORGE_HOST` | `host` | `127.0.0.1` | 容器内使用 `0.0.0.0` |
| `FLOWFORGE_PORT` | `port` | `8000` | 1–65535 |
| `FLOWFORGE_WORKERS` | `workers` | `1` | 根据 CPU/内存设为 ≥2 |
| `FLOWFORGE_LOG_LEVEL` | `log_level` | `INFO` | 禁止 `DEBUG` |
| `FLOWFORGE_DATABASE_URL` | `database_url` | `sqlite:///flowforge.db` | PostgreSQL，启用 TLS |
| `FLOWFORGE_REDIS_URL` | `redis_url` | 空 | `rediss://` 或受信内网 |
| `FLOWFORGE_SECRET_KEY` | `secret_key` | 空 | 随机生成且 ≥32 字符 |
| `FLOWFORGE_FEATURE_FLAGS` | `feature_flags` | `{}` | JSON 对象或 `k=v` 列表 |
| `FLOWFORGE_REQUEST_TIMEOUT` | `request_timeout` | `30.0` | 大于 0，按上游延迟调整 |
| `FLOWFORGE_MAX_REQUEST_BODY` | `max_request_body` | `10485760` | 按业务负载调整并前置限流 |

`.env` 可通过 `parse_dotenv()` 解析；`${VAR}` 仅展开此前已定义变量且只展开一层。日志和诊断中只输出 `settings.redacted()`，禁止打印原始配置字典。

## PostgreSQL 与 Redis

1. 准备 `.env`（权限 `600`）或由编排平台注入变量，不要提交到版本库。
2. 启动依赖并等待健康：`docker compose up -d postgres redis`，再用 `docker compose ps` 确认均为 `healthy`。
3. 再启动应用：`docker compose up -d app`。`app` 已通过 `depends_on.condition: service_healthy` 等待两者就绪。
4. 密码若含 URL 保留字符，应对密码做 URL 编码后再拼接连接串；条件允许时使用独立随机密码并定期轮换。
5. 数据卷 `postgres-data`、`redis-data` 位于持久化存储；跨主机部署时使用受管数据库/缓存或支持复制与快照的存储驱动。
6. 网络边界只开放应用端口，PostgreSQL/Redis 不应暴露到公网；Redis 始终开启 `requirepass` 和 AOF。

## 数据库迁移

1. 发布前先备份，再停止写入或进入维护窗口。
2. 使用与生产镜像相同版本执行仓库既有的数据库迁移入口；迁移任务只运行一次，失败时立即终止应用发布。
3. 迁移与代码保持向后兼容，采用“先扩展、后切换、再清理”的多阶段变更；大表变更评估锁表时间。
4. 验证表结构版本、关键索引和读写探针后再滚动更新应用实例。
5. 保留回滚预案；涉及破坏性迁移时准备反向脚本，并先在预生产环境演练。

## 备份与恢复

- PostgreSQL 每日逻辑备份并异地保存，保留周期按 RPO/RTO 制定：
  `docker compose exec -T postgres pg_dump -U "${POSTGRES_USER:-flowforge}" -d "${POSTGRES_DB:-flowforge}" -Fc > flowforge-$(date +%F).dump`
- 恢复前先校验备份并停止应用写入：
  `docker compose exec -T postgres pg_restore -U "${POSTGRES_USER:-flowforge}" -d "${POSTGRES_DB:-flowforge}" --clean --if-exists < flowforge-YYYY-MM-DD.dump`
- Redis 作为缓存/队列数据时执行 `BGSAVE` 并备份 `appendonlydir`/RDB；同时确认真实任务事实源可重建缓存。
- 每月至少执行一次恢复演练，记录耗时、数据一致性和失败原因；备份加密并限制访问权限。

## 监控与告警

- 存活：应用进程、HTTP 探针与重启次数；就绪：数据库连接、Redis 连接及迁移状态。
- 资源：CPU、内存、磁盘、容器 OOM、PostgreSQL 连接数/慢查询/复制延迟、Redis 内存/持久化失败。
- 业务：请求速率、错误率、P95/P99 延迟、队列积压、工作流失败率和外部依赖超时。
- 安全：认证失败、异常请求体、配置校验失败、TLS 错误和密钥轮换事件。
- 告警：5xx 错误率、延迟 SLO、依赖不健康、磁盘使用率 >80%、备份失败均应立即通知值班人员。

## 故障排查

| 现象 | 检查 | 处理 |
| --- | --- | --- |
| 应用启动即退出 | `docker compose logs app`、`validate()` 输出 | 修正缺失密钥、非法端口/URL 或生产弱密钥 |
| `depends_on` 一直等待 | `docker compose ps`、PostgreSQL/Redis 日志 | 检查密码变量、数据卷权限和容器健康检查 |
| 数据库连接失败 | 连接串、DNS、防火墙、`pg_isready` | 核对用户/库名、密码 URL 编码与网络策略 |
| Redis 鉴权失败 | `REDISCLI_AUTH`、`requirepass`、ACL | 统一环境变量，重启相关服务并验证 `PONG` |
| 磁盘持续增长 | 数据卷、日志、Redis AOF/RDB | 配置日志轮转、清理临时文件，扩容或归档备份 |
| 请求超时/413 | `request_timeout`、`max_request_body`、反向代理限制 | 对齐代理与 `AppSettings` 限制并排查慢依赖 |
| 生产出现明文或配置告警 | `prod_warnings()`、启动日志 | 启用数据库/Redis TLS，关闭 DEBUG，更换强密钥 |
