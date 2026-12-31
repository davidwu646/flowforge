# PostgreSQL 适配器

FlowForge v0.8 的 PostgreSQL 适配层位于 `flowforge.adapters`，核心引擎与适配器均不依赖
`psycopg` 等第三方包。DB-API 2.0 连接由部署方通过可注入的连接工厂提供，适配器生成 PostgreSQL
原生的 `%s` 占位符 SQL、`jsonb` 列和 `FOR UPDATE SKIP LOCKED` 排队语义，适合通过 Pydantic/psycopg/
其他 PEP 249 驱动接入生产环境。

## 模块布局

- `adapters/errors.py`：`AdapterError` 与连接、查询、冲突、未找到、迁移错误子类。
- `adapters/postgres_config.py`：`PostgresConfig`、环境变量加载与 DSN 脱敏。
- `adapters/postgres_pool.py`：基于 `queue.Queue` 的有界连接池与统计快照。
- `adapters/postgres_migrations.py`：六表版本化 DDL、纯函数 `migration_plan()` 与幂等 `migrate()`。
- `adapters/postgres_repos.py`：SQL 构造纯函数与工作流、运行、Outbox 三个仓储。
- `adapters/postgres_health.py`：`SELECT 1` 延迟统计、`QueryTimer`/SQL 指纹与 `ReadWriteRouter`。
- `adapters/postgres.py`、`adapters/__init__.py`：公共门面与统一导出。

## 配置

```python
from flowforge.adapters import PostgresConfig, make_pool, make_connection_factory

config = PostgresConfig.from_env()  # 前缀 FLOWFORGE_PG_
# 或显式构造
config = PostgresConfig(
    host="db.internal",
    port=5432,
    dbname="flowforge",
    user="flowforge",
    password="***",
    sslmode="require",
    pool_size=10,
    pool_timeout=5.0,
    statement_timeout_ms=30_000,
)
```

环境变量：`FLOWFORGE_PG_HOST`、`PORT`、`DBNAME`、`USER`、`PASSWORD`、`SSLMODE`、`POOL_SIZE`、
`POOL_TIMEOUT`、`STATEMENT_TIMEOUT_MS`（大小写不敏感，空值使用默认值）。

安全约定：

- `config.dsn()`（别名 `redacted_dsn()`）始终遮蔽密码为 `:***`，可用于日志和错误上报。
- `config.connection_dsn()`（别名 `raw_dsn()`、`real_dsn()`）才包含真实密码，只应交给驱动。
- `repr(config)` 同样脱敏，不泄露密码。
- `make_connection_factory(config)` 仅在工厂被调用时 `importlib.import_module("psycopg")`，并在
  `connect(dsn, options="-c statement_timeout=...")` 中设置语句超时；也可直接注入自己的工厂：

```python
pool = make_pool(config, connection_factory=lambda: driver.connect(config.connection_dsn()))
```

## 连接池

```python
with pool.acquire() as conn:      # 健康检查 SELECT 1；异常时回滚并归还
    ...
```

- 基于 `queue.Queue` 的有界池；`acquire(timeout=None)` 支持上下文管理器，池满时等待并在超时后抛出
  `AdapterConnectionError`。
- 空闲连接复用前执行 `SELECT 1` 健康检查；坏连接丢弃并重建，工厂连续返回坏连接时会抛出连接错误。
- `pool.discard(conn)` 将当前借出的连接标记为归还时销毁；`pool.close()` 关闭全部空闲连接并拒绝新借出。
- `pool.stats()` 返回 `PoolStats`，包含 `checked_out`、`created`、`discarded`、`idle`、`max_size`、
  `waiting`、`closed`；`pool.snapshot()` 返回便于导出的字典。

## 迁移

`MIGRATIONS` 是版本化迁移元组，当前版本 1 创建以下表：

| 表 | 关键内容 |
| --- | --- |
| `workflows` | `workflow_id` 主键、`definition JSONB`、乐观锁 `version`、`created_at`/`updated_at`、`deleted_at` 软删除 |
| `workflow_versions` | `(workflow_id, version)` 主键、`definition JSONB`、内容哈希唯一约束、`created_at` |
| `runs` | `run_id` 主键、`status`、`run_json JSONB`、`version`、`started_at`/`finished_at`、`deleted_at` |
| `node_runs` | `(run_id, node_id)` 主键、`idempotency_key`、状态/尝试次数、`output`/`error` JSONB |
| `outbox` | `id` 主键、`payload JSONB`、`published_at`、`attempts`、`next_attempt_at`、唯一约束与待发布索引 |
| `audit_log` | `sequence` 主键、事件与资源字段、`metadata JSONB`、哈希链字段、`created_at` |

迁移执行：

```python
from flowforge.adapters import MIGRATIONS, PostgresConnectionPool, migrate, migration_plan

pending = migration_plan([])      # 纯函数，返回按版本排序的待执行迁移列表
applied = migrate(pool_or_connection)  # 幂等：创建 schema_migrations 并只执行未记录版本
```

- `migrate()` 在事务中执行 DDL 并写入 `schema_migrations(version, name, applied_at)`，已应用版本跳过；
  重复调用返回空列表。DDL 本身也使用 `IF NOT EXISTS`，便于多实例竞争下安全启动。
- 任何语句失败都会回滚并抛出 `AdapterMigrationError`。
- 部署建议：在生产发布流程中单独执行迁移（推荐主库维护窗口），应用启动时只做迁移检查；多副本部署时
  由单个发布任务执行迁移，其余实例等待该任务完成。迁移后保留 `schema_migrations` 以审计版本。

## 仓储与 SQL

```python
workflows = PostgresWorkflowRepository(pool)
runs = PostgresRunRepository(pool)
outbox = PostgresOutboxRepository(pool)
```

仓储接受连接或 `PostgresConnectionPool`，内部方法在事务内执行：

- `PostgresWorkflowRepository`
  - `save()` 使用 `INSERT INTO workflows ... ON CONFLICT (workflow_id) DO UPDATE ... RETURNING version`，
    支持 `expected_version` 乐观锁，冲突时抛出 `AdapterConflictError`。
  - `get()` 只返回未软删除记录；`list(limit, after)` 使用 `workflow_id > %s` 的 keyset 分页。
  - `delete()` 为软删除：设置 `deleted_at`、递增 `version` 并返回是否删除。
- `PostgresRunRepository`
  - `create()` 插入运行快照并返回版本；`update_status(run_id, status, expected_version=...)` 使用
    `WHERE run_id = %s AND version = %s` 乐观锁并同步更新 `run_json` 中的状态，版本不匹配时抛出
    `AdapterConflictError`，记录不存在时抛出 `AdapterNotFoundError`。
  - `list_by_workflow(workflow_id, limit, after, status)` 使用 `run_id > %s` keyset 分页。
  - `claim_pending(limit)` 构造 `SELECT ... FOR UPDATE SKIP LOCKED` 的原子领取 SQL，返回已转为 `running`
    的运行记录。
- `PostgresOutboxRepository`
  - `append(event)` 写入带 JSONB payload 的事件。
  - `fetch_unpublished(limit, now)` 按 `created_at, id` 取待发布事件。
  - `mark_published(event_ids, published_at)` 使用 `WHERE id = ANY(%s)` 批量标记并返回更新数量。

SQL 构造已拆为纯函数，便于无数据库单测与审查：
`build_upsert_workflow`、`build_get_workflow`、`build_list_workflows`、`build_soft_delete_workflow`、
`build_insert_run`、`build_get_run`、`build_update_run_status`、`build_list_runs_by_workflow`、
`build_claim_pending`、`build_append_outbox`、`build_fetch_unpublished`、`build_mark_published`。
所有占位符均为 `%s`，不使用驱动专属的命名参数。

## 健康检查、慢查询与读写路由

```python
from flowforge.adapters import (
    PostgresHealthChecker, QueryTimer, ReadWriteRouter, fingerprint_sql,
)

checker = PostgresHealthChecker(pool)
health = checker.check()  # {"healthy": True, "latency_ms": ..., "latency": LatencyStats, "pool": {...}}

timer = QueryTimer(threshold_ms=200.0)
with timer.timed("SELECT * FROM runs WHERE run_id = 'run-1'"):
    ...

router = ReadWriteRouter(primary_pool, [replica_a, replica_b])
router.execute_write(lambda target: ...)  # 始终走主库
router.execute_read(lambda target: ...)   # 副本轮询；失败副本立即摘除并回退主库
```

- `PostgresHealthChecker` 执行 `SELECT 1`，累计采样数、成功/失败数、最近/最小/最大/平均延迟，并附带
  连接池指标快照；探测失败的连接会被丢弃。
- `fingerprint_sql(sql)` 是纯函数：去除注释、字符串/美元引用字面量、数字，将多空格折叠为单空格并
  去除末尾分号，例如 `SELECT * FROM runs WHERE id = 'a' AND version = 1` 与版本为 `99` 的查询得到
  相同指纹。
- `QueryTimer` 仅在耗时严格超过阈值时记录 `SlowQuery(fingerprint, sql, duration_ms)`，支持
  `max_records` 环形上限、`snapshot()` 与 `clear()`。
- `ReadWriteRouter` 写请求始终返回主库；读请求在健康副本间轮询，副本异常后立即摘除，超过冷却时间
  (`replica_cooldown_s`) 后允许探测/恢复（可注入 `health_check`）；全部副本不可用时回退主库。
  支持注入时钟以便测试，`snapshot()` 暴露各副本健康状态与失败/成功计数。

## 部署注意事项

1. **驱动隔离**：不要在核心包内 `import psycopg`；只能通过连接工厂或 `make_connection_factory()` 延迟
   加载。测试使用 fake 连接，不依赖真实数据库。
2. **连接池大小**：`pool_size` 应结合 PostgreSQL `max_connections` 与副本数设置，所有应用实例的
   连接数之和必须为运维连接和管理连接预留余量；`pool_timeout` 应小于上游请求超时。
3. **语句超时**：`statement_timeout_ms` 会传入连接选项；同时建议为迁移、批量清理等运维语句设置
   明确的超时与锁等待上限，避免 DDL 阻塞业务写入。
4. **副本一致性**：读副本存在复制延迟；需要强一致读（例如刚写入后立即读取）的路径应直接使用
   `router.writer()`。副本故障摘除只是进程内状态，跨实例需结合外部负载均衡健康检查。
5. **事务与重试**：仓储方法使用显式事务；业务层在 `AdapterConflictError` 时应重新读取最新版本后决定
   重试或放弃，在连接错误时应按幂等键重试，避免重复写入 Outbox 事件。
6. **Outbox 与审计**：生产环境建议定时任务批量调用 `fetch_unpublished()`/`mark_published()`，并为
   `outbox` 与 `audit_log` 配置保留/归档策略；对敏感字段不要写入日志，连接串只能使用
   `config.dsn()` 的脱敏结果。
7. **安全**：生产必须使用 `sslmode=require` 或 `verify-full`，密码通过密钥管理器或环境变量注入，
   禁止提交真实密码或将 `connection_dsn()` 输出到日志。

## Redis 适配器

Redis 生产适配层与 PostgreSQL 适配层共享 `flowforge.adapters` 包与 `AdapterError` 异常体系，
同样采用客户端协议注入：核心包不 `import redis`，调用方传入与 `redis.Redis` 兼容的 duck-typed
客户端即可。所有 key 和 channel 默认使用 `namespace:domain:id` 三段式命名空间；每段只允许
ASCII 字母、数字、点、下划线和连字符，不允许冒号、斜杠、通配符和空白字符。请在接入时校验
`RedisNamespace` 或 `build_key()`。

### 客户端、配置与命名空间

```python
from flowforge.adapters import RedisConfig, RedisNamespace, build_key

config = RedisConfig.from_env()  # 前缀 FLOWFORGE_REDIS_
config = RedisConfig.from_url("rediss://app:secret@cache.internal:6380/2")
config = RedisConfig(host="cache.internal", port=6379, db=0, password="secret",
                     socket_timeout=2.0)

namespace = RedisNamespace("flowforge")
key = namespace.key("cache", "user-1")  # flowforge:cache:user-1
```

- `RedisConfig` 支持 `redis://` 与 `rediss://`，解析 host、port、db、username、password 和
  `socket_timeout`；`from_env()` 支持 `FLOWFORGE_REDIS_URL`、`HOST`、`PORT`、`DB`、`USERNAME`、
  `PASSWORD`、`SOCKET_TIMEOUT`，显式字段覆盖 URL 值。
- `config.redacted_url()` / `config.dsn()` / `repr(config)` 始终遮蔽密码；只有
  `config.connection_url()` 返回带真实凭据的驱动连接串。
- `RedisClient` 定义 `get`/`set(nx, px)`/`delete`/`incr`/`expire`/`eval`/`publish`/
  `subscribe`/`psubscribe` 以及缓存标签所需的 Set 命令最小集。`build_key()`、`RedisNamespace` 拒绝
  非法字符，避免跨命名空间覆盖与通配符注入。

### 分布式锁

```python
from flowforge.adapters import RedisLock, RedlockLite

lock = RedisLock(client, namespace="flowforge", ttl_seconds=30, wait_timeout=5)
with lock.acquire("order-42") as handle:
    handle.extend()          # 续期；锁已丢失时抛出 LockLostError
    ...

quorum_lock = RedlockLite([client_a, client_b, client_c], namespace="flowforge")
with quorum_lock.acquire("order-42"):
    ...
```

- `acquire()` 使用 `SET key token NX PX ttl` 并生成随机 token；竞争失败时按可配置的指数退避重试，
  超出 `wait_timeout` 抛出 `LockTimeoutError`。测试可注入 `clock`、`sleeper` 与 `token_factory`。
- `release()` 与 `extend()` 都执行 token 校验 Lua 常量脚本（`LOCK_RELEASE_SCRIPT`、
  `LOCK_EXTEND_SCRIPT`），仅持有者可删除或续期；`extend()` 返回 0 时标记句柄失效并抛出
  `LockLostError`。上下文管理器退出时始终尝试释放。
- `LockHandle` 不泄露 token，`release()` 对已释放句柄是幂等的；`RedlockLite` 以 N 个实例的多数派
  (`N // 2 + 1`) 获取、续期与释放，未达多数派时会回滚已获得的实例。

### 缓存

```python
from flowforge.adapters import RedisCache, RedisLock

cache = RedisCache(client, namespace="flowforge", ttl_seconds=300,
                   negative_ttl_seconds=30)
cache.set("user-1", {"name": "Ada"}, tags=("users",))
value = cache.get_or_load(
    "user-1",
    loader=lambda: load_user("user-1"),
    distributed_lock=RedisLock(client, namespace="flowforge"),
)
cache.invalidate_tag("users")
```

- `set()` 将任意 JSON 可序列化值写入带毫秒 TTL 的 key；`get()` 解析 JSON，缺失时返回默认值。
  `get_entry()` 可区分普通缺失与负缓存命中，`stats()` 返回 `hits/misses/loads` 快照。
- `get_or_load()` 使用进程内 single-flight 合并同 key 的并发加载；可选的分布式锁在跨实例场景下进一步
  串行化，获取锁后再次读取缓存避免重复加载。loader 返回 `None` 且 `cache_none=True` 时写入
  `NEGATIVE_SENTINEL`，按 `negative_ttl_seconds` 短 TTL 过期。
- `tags` 将 key 索引到 `cache-tag` Set；`invalidate_tag()` 删除标签下的所有 key 并清理索引。标签值
  须满足命名空间字符校验。

### 发布与订阅

```python
from flowforge.adapters import RedisPubSub, psubscribe_args

bus = RedisPubSub(client, namespace="flowforge")
bus.publish("orders", {"order_id": "o-1"}, event_type="order.created")

for message in bus.subscribe("orders", source=message_iterator):
    print(message.id, message.type, message.payload)

patterns = psubscribe_args(["flowforge:events:*"])
pubsub = client.psubscribe(*patterns)
```

- `publish()` 发送 `{"id", "ts", "type", "payload"}` JSON 信封（`publish_message()` 用于已构建
  信封）；publish 返回值解析为订阅者数量。
- `Subscription` 迭代注入的消息源，兼容 redis-py `{"type": "message", "channel", "data"}`、
  `listen()` 产出和纯信封输入；默认过滤 `heartbeat`、`ping`、`pong` 心跳及 subscribe/unsubscribe
  确认消息；`filter_heartbeats=False` 可保留控制消息。重复迭代会按迭代器耗尽语义结束，`close()` 可
  关闭并重置。
- `psubscribe()`/`psubscribe_args()` 接收模式序列并展开为 `client.psubscribe(*patterns)` 参数；信封
  格式错误或缺少字段时抛出 `RedisPubSubError`。

### 分布式限流

```python
from flowforge.adapters import RateLimitRule, RedisRateLimiter

limiter = RedisRateLimiter(client, namespace="flowforge")
result = limiter.check_fixed("api-tenant-a", limit=100, window_seconds=60)
result = limiter.check_sliding("api-tenant-a", limit=100, window_seconds=60, cost=2)
multi = limiter.check_many(
    {
        "global": 10_000,
        "user-alice": 100,
        "workflow-orders": 500,
    },
    window_seconds=60,
)
```

- 固定窗口脚本 `FIXED_WINDOW_SCRIPT` 原子递增并在首次写入时设置 `PEXPIRE`；滑动窗口脚本
  `SLIDING_WINDOW_SCRIPT` 使用有序集合并按可注入时钟清理窗口外成员。`RateLimitResult` 包含
  `allowed`、`remaining`、`reset_after`、`limit` 与 `window_seconds`。
- `check_many()` 接收规则映射或 `RateLimitRule` 序列，通过单次多 key Lua 脚本同时校验全局、用户、
  工作流等维度；任一维度不足时所有维度都不写入（`MULTI_FIXED_WINDOW_SCRIPT` /
  `MULTI_SLIDING_WINDOW_SCRIPT`）。同一调用要求共享 `window_seconds`，返回 `failed_key` 与各维度结果。
- `cost` 必须为正整数且不得超过任一规则限额；非法时钟、key、策略或脚本返回值都会转为结构化异常。

### 幂等键存储

```python
from flowforge.adapters import IdempotencyState, RedisIdempotencyStore

store = RedisIdempotencyStore(client, namespace="flowforge", ttl_seconds=86_400)
claim = store.claim("api", "order-42", request_fingerprint)
if claim.state is IdempotencyState.NEW:
    result = handle_request()
    claim = store.complete("api", "order-42", claim.lease, 201, result)
# 重复请求：claim.state == COMPLETED 时直接回放 claim.status/claim.body
```

- `claim()` 首次写入 `in_progress` 记录并返回一次性 lease；同指纹重复请求返回 `IN_PROGRESS`（含
  `retry_after_seconds`），已完成请求返回 `COMPLETED` 及缓存的状态码、响应体，指纹不一致返回
  `CONFLICT`。过期或失败的 `in_progress` 记录可重新 claim。
- `complete()` 仅在 lease 匹配时写入终态与结果缓存并重置 TTL；`fail()`/`release()` 仅在 lease 匹配时
  删除进行中记录，已完成记录不会被失败请求覆盖。租约过期、缺失或冲突会抛出
  `RedisIdempotencyError`，非法参数抛出 `RedisValidationError`。
- 内部 key 使用 `scope` 长度前缀编码为单个合法 `id` 段（例如 `3.api.order-1`），避免不同
  scope/key 切分产生碰撞；`begin()` 是 `claim()` 的兼容别名。
- 三条状态转换均通过 `IDEMPOTENCY_CLAIM_SCRIPT`、`IDEMPOTENCY_COMPLETE_SCRIPT`、
  `IDEMPOTENCY_FAIL_SCRIPT` 执行，不依赖进程内状态，适用于多实例 API 网关。

### Redis 部署与测试约定

- 生产环境通过注入的 redis-py 客户端设置连接池、健康检查和 TLS；`rediss://` 表示 TLS，密码应来自
  密钥管理器或 `FLOWFORGE_REDIS_PASSWORD`，日志只使用脱敏 URL。
- 锁的 TTL 应大于最长业务执行时间并定期 `extend()`；缓存更新与标签删除不是同一 Redis 事务，强一致
  场景应在业务层用版本号或锁协调。
- 测试使用 `tests/fake_redis.py` 的 `FakeRedis`：内存 dict/Set/ZSet、注入时钟、脚本标识分发和
  publish 记录，不要求本机运行 Redis；所有时间相关行为均可确定性测试。
