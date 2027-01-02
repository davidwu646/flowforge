# FlowForge

FlowForge 是一个开源、可自部署的工作流自动化平台，面向开发者与小团队。它把定时任务、Webhook、数据同步、通知、审批和报表等重复工作编排为可视化与代码双模式的 DAG 工作流。

当前仓库包含 **v0.1 核心引擎**、**v0.2 调度与触发**、**v0.3 内置节点库**、**v0.4 持久化/API/安全闭环**与 **v0.5 前端仪表盘与平台深化**（版本 0.5.0）：不可变领域模型、JSON 序列化、结构校验、DAG 环检测、确定性拓扑排序、同步执行引擎、五字段 cron 调度与 misfire 策略、HMAC-SHA256 Webhook 验签、优先级运行队列与并发/背压控制、按节点 `config.kind` 分发的内置节点、零第三方依赖的内存/SQLite 仓储、事务 Outbox、密钥保险库、API 密钥与 scope 权限、审计哈希链及查询/导出服务、令牌桶限流与幂等存储、指标/健康检查/结构化日志、`WorkflowService` 应用服务、标准库 WSGI REST JSON API 与 CLI，以及零构建运行监控仪表盘、统一任务队列/租约与 Redis Streams 协议适配、WSGI 防护中间件、工作流可移植包、执行检查点与恢复、凭据管理与轮换、工作流版本/差异、用量计量与配额、JSON/ZIP 备份与原子恢复。节点 HTTP 客户端使用标准库 `urllib`，WSGI 服务使用标准库 `wsgiref`，SQLite 适配器使用标准库 `sqlite3`，时区解析使用标准库 `zoneinfo`；核心、应用服务与 HTTP 适配均不依赖 FastAPI、SQLAlchemy 或 Redis。

## 架构

项目采用六边形架构与领域驱动设计，领域层不包含 I/O 或基础设施代码：

```text
src/flowforge/
├── __init__.py              # 公共 API 与版本号
├── py.typed                 # PEP 561 类型标记
├── domain/
│   ├── __init__.py          # 领域层导出
│   ├── enums.py             # NodeType、RunStatus
│   ├── errors.py            # 带结构化字段的异常体系
│   ├── models.py            # Node/Edge/Workflow 不可变模型与序列化
│   └── dag.py               # DAG 校验、拓扑排序、度数与上下游查询
├── engine/
    ├── __init__.py          # 引擎层导出
    ├── handlers.py          # NodeHandler 协议与兼容 type/kind 的 HandlerRegistry
    ├── context.py           # ExecutionContext 与安全模板解析
    ├── retry.py             # RetryPolicy 退避、抖动与可注入睡眠
    ├── models.py            # NodeResult、NodeRun、WorkflowRun、ErrorRecord
    ├── events.py            # 执行事件与观察者类型
    ├── checkpoint.py        # 执行检查点、完整性校验与可恢复 Runner
    ├── clock.py             # 可注入系统时钟
    └── runner.py            # FailurePolicy 与拓扑 WorkflowRunner
├── nodes/
│   ├── __init__.py          # register_builtin_nodes 与节点公共导出
│   ├── catalog.py           # 节点目录元数据（kind、说明、配置 schema）
│   ├── primitives.py        # trigger/manual、action/set_fields|transform
│   ├── json_nodes.py        # action/json_transform
│   ├── collections.py       # action/filter_rows|sort_rows|group_aggregate|dedupe_rows
│   ├── csv_nodes.py         # action/csv_parse、action/csv_format
│   ├── condition.py         # condition/if 与白名单比较运算符
│   ├── switch.py            # condition/switch 多路分支（首个命中 + default）
│   ├── loop.py              # loop/for_each
│   ├── delay.py             # delay/wait（可注入 sleep）
│   ├── http_request.py      # action/http_request（urllib、SSRF、可注入 transport）
│   ├── notify.py            # action/webhook_notify、slack_notify、chat_webhook（签名/模板/脱敏）
│   ├── file_nodes.py        # action/file_read、file_write、file_list（file_root 沙箱）
│   ├── email_nodes.py       # action/send_email（smtplib、EmailTransport 可注入）
│   ├── subworkflow.py       # action/sub_workflow（SubWorkflowResolver、环与深度保护）
│   ├── paths.py             # 安全路径与引用解析
│   └── errors.py            # 节点与 HTTP 结构化错误
├── persistence/
│   ├── __init__.py          # 持久化公共 API 导出
│   ├── protocols.py         # WorkflowRepository/RunRepository/OutboxStore/SecretVault
│   ├── memory.py            # 线程安全内存仓储与 Outbox（深拷贝隔离）
│   ├── sqlite.py            # sqlite3 迁移、JSON 列、事务与原子 save_run_with_events
│   ├── dbapi.py             # PEP 249 通用 SQL 适配器（可注入连接工厂，?/%s）
│   ├── models.py            # OutboxEvent 与 JSON 冻结/时间工具
│   ├── vault.py             # 环境变量/内存 SecretVault 与 secret:// 解析
│   └── errors.py            # 版本冲突、重复记录、密钥错误（不含密钥值）
├── credentials/
│   ├── __init__.py          # 凭据公共 API 导出
│   ├── models.py            # 凭据类型、字段 schema、版本元数据与脱敏
│   ├── service.py           # 凭据 CRUD、双版本轮换、引用解析与过期查询
│   └── errors.py            # 凭据校验/解析/轮换/保险库结构化错误
├── scheduling/
│   ├── __init__.py          # 调度公共 API 导出
│   ├── cron.py              # 五字段 cron 解析、匹配与下次触发时间
│   ├── models.py            # Schedule 与 MisfirePolicy
│   ├── scheduler.py         # Scheduler、内存 ScheduleStore、ConcurrencyGuard
│   └── errors.py            # Cron/时区/重复/缺失调度错误
├── triggers/
│   ├── __init__.py          # 触发公共 API 导出
│   ├── dispatch.py          # RunRequest、RunQueue、Dispatcher 与幂等/重试
│   ├── webhook.py           # WebhookEndpoint、WebhookReceiver 与 HMAC 验签
│   └── errors.py            # Webhook 验签/重放/禁用/负载错误
├── auth/
│   ├── __init__.py          # 鉴权公共 API 导出
│   ├── models.py            # Principal、API Key 元数据与 scope 运算
│   ├── service.py           # PBKDF2 哈希、内存 API Key 存储与校验
│   └── errors.py            # 鉴权与 scope 结构化错误
├── audit/
│   ├── __init__.py          # 审计公共 API 导出
│   ├── models.py            # AuditEvent、SHA-256 哈希链与规范化 JSON
│   ├── store.py             # 线程安全内存审计日志、脱敏与 verify_chain
│   ├── export.py            # JSONL 导出/导入校验与归档清单校验
│   ├── service.py           # 查询分页、链校验报告、导出导入与保留归档
│   └── errors.py            # 审计校验与链完整性错误
├── apiprotection/
│   ├── __init__.py          # API 防护公共 API 导出
│   ├── rate_limit.py        # 按 key/principal 隔离的令牌桶限流器
│   ├── idempotency.py       # 带 lease 与 TTL 的幂等键状态机
│   ├── models.py            # 限流/幂等结果与请求指纹
│   ├── _validation.py       # 内部输入校验辅助
│   └── errors.py            # 限流/幂等结构化错误
├── queue/
│   ├── __init__.py          # 队列公共 API 导出
│   ├── protocol.py          # TaskQueue 与 RedisStreamsClient 协议
│   ├── models.py            # QueueTask、ClaimedTask 租约与 DeadLetter
│   ├── memory.py            # 线程安全内存队列、重试退避与死信
│   ├── redis_adapter.py     # Redis Streams 懒加载/协议适配器
│   └── errors.py            # 队列校验与后端错误
├── worker/
│   ├── __init__.py          # 工作者公共 API 导出
│   ├── models.py            # WorkerLease、TaskClaim、HeartbeatRecord 与停机报告
│   ├── lease.py             # LeaseManager 协议与单调 fencing token 内存实现
│   ├── heartbeat.py         # 心跳监控、失联判定与优雅停机运行时
│   └── errors.py            # 租约、fencing 与心跳结构化错误
├── observability/
│   ├── __init__.py          # 可观测性公共 API 导出
│   ├── metrics.py           # Counter/Gauge/Histogram、基数上限与 Prometheus 渲染
│   ├── health.py            # 健康检查注册表、汇总状态与异常隔离
│   ├── structured_logging.py# 单行 JSON 日志与递归敏感字段脱敏
│   └── errors.py            # 指标与健康检查结构化错误
├── metering/
│   ├── __init__.py          # 计量公共 API 导出
│   ├── models.py            # UsageEvent、QuotaDefinition 与窗口模型
│   ├── service.py           # 用量记录、原子配额检查与报表聚合
│   └── errors.py            # 配额超限与计量存储错误
├── backup/
│   ├── __init__.py          # 备份公共 API 导出
│   ├── service.py           # 清单校验、JSON/ZIP 导出与原子恢复
│   └── errors.py            # 备份完整性、版本与恢复冲突错误
├── tenancy/
│   ├── __init__.py          # 多租户公共 API 导出
│   ├── models.py            # Workspace、Membership、角色权限矩阵、邀请与配额
│   ├── service.py           # 工作区、成员、邀请加入与配额管理服务
│   ├── guard.py             # 仓储隔离守卫、跨租户拒绝与审计钩子
│   └── errors.py            # 权限、邀请、跨租户与配额结构化错误
├── app/
│   ├── __init__.py          # 应用层公共 API 导出
│   ├── dashboard.py         # 零构建运行监控仪表盘（自包含 HTML/CSS/JS、严格 CSP、WSGI 挂载）
│   ├── errors.py            # NotFound/Conflict/Validation 应用错误与 HTTP 状态码
│   ├── middleware.py        # WSGI 鉴权/限流/幂等/审计中间件
│   ├── service.py           # WorkflowService、Page 与运行/调度/触发/Outbox 编排
│   └── wsgi.py              # 标准库 WSGI REST JSON API、鉴权、Webhook 与请求限制
├── portability.py           # workflow JSON bundle 格式校验、序列化与原子读写
├── versioning.py            # 工作流版本历史、内容摘要、回滚与版本差异
├── workflow_diff.py         # 工作流结构与敏感字段脱敏差异
└── cli.py                   # python -m flowforge.cli：validate/run/export/import/doctor/runs/nodes/version/serve
```

设计约束：

- **零运行时依赖**：`pyproject.toml` 中 `dependencies = []`，核心领域逻辑可独立测试。
- **可选基础设施**：FastAPI、SQLAlchemy、Redis 仅通过 `api`、`db`、`redis` extras 声明；核心不导入这些依赖，FastAPI 可挂载 WSGI 应用，SQLAlchemy/Redis 适配后续按需引入。
- **不可变模型**：模型使用冻结数据类，节点与边集合为元组，节点配置递归冻结为只读映射/元组。
- **结构化错误**：校验、环检测、节点查询和反序列化错误均携带 `code`、`message`、`details` 及专用属性。
- **确定性图算法**：Kahn 拓扑排序使用最小堆稳定选择就绪节点；检测到环时通过 DFS 返回闭合环路径，例如 `a -> b -> c -> a`。
- **兼容的 kind 分发**：`HandlerRegistry.register(NodeType, handler)` 保持原有行为；`register_kind(NodeType, kind, handler)` 可按 `config.kind` 注册多个节点。Runner 通过 `get_for_node()` 预检并在执行时分发，旧代码无需修改。
- **安全默认**：路径与模板解析均不使用 `eval`；`http_request` 默认拒绝私网/本地地址和 URL 内嵌凭据，错误中的查询参数与敏感头会被脱敏；文件节点仅允许访问宿主注入的 `file_root` 内路径。
- **六边形持久化**：`WorkflowRepository`、`RunRepository`、`OutboxStore` 与 `SecretVault` 均为 `typing.Protocol` 端口；内存实现使用锁与深拷贝隔离，SQLite 实现使用参数化查询、`schema_migrations` 版本表、事务和乐观并发 `expected_version` 校验；通用 DB-API 适配器通过可注入连接工厂复用同一套 SQL，支持 SQLite `?` 与 PostgreSQL `%s`/`format` 参数风格。
- **应用边界**：`WorkflowService` 通过依赖注入组合仓储、Runner、`HandlerRegistry`、`Scheduler`、`RunQueue` 与 `WebhookReceiver`，负责工作流校验、CRUD、同步运行、调度与触发入队以及 `WorkflowRun` 与 Outbox 事件的原子保存。
- **零依赖 HTTP**：`create_wsgi_app()` 提供标准库 WSGI JSON API；鉴权使用 `hmac.compare_digest`，健康检查与 Webhook 接收公开（Webhook 使用 HMAC 验签），错误统一为结构化 JSON。
- **零构建仪表盘**：`create_dashboard_app()` 与 `mount_dashboard()` 提供自包含 HTML/CSS/JS 运行监控页，无外部 CDN 或打包步骤；所有响应带严格 CSP，动态数据经服务端转义并使用原生 `fetch`/`textContent` 安全渲染，且不会把 API Key 写入页面。
- **可恢复与可迁移**：检查点按节点生命周期持久化并在恢复时跳过已完成节点；工作流可移植包只包含定义且采用原子 `0600` 写入；备份包带清单摘要、计数、审计链头与凭据元数据（不含明文密钥），恢复前完整校验并支持原子回滚。
- **队列与防护解耦**：`TaskQueue` 抽象统一优先级、可见性超时租约、幂等、退避与死信；Redis Streams 适配器只依赖鸭子类型客户端并按需懒加载，`FlowForgeMiddleware` 以可插拔端口组合鉴权、限流、幂等和审计。
- **安全凭据边界**：`CredentialService` 将密文写入 `SecretVault`，仓储仅保存元数据；`resolve_parameters()` 仅解析 `{{credential:name.field}}`，异常、运行记录、检查点、审计与备份均不包含明文值。

标识符约束：工作流、节点和边端点 ID 必须匹配 `^[A-Za-z][A-Za-z0-9_-]{0,63}$`。节点配置必须是 JSON 兼容值（有限浮点数、字符串、布尔值、`null`、对象与数组）。

## 快速开始

要求 Python 3.12 或更高版本。核心引擎无需安装任何第三方包：

```bash
PYTHONPATH=src python3 - <<'PY'
from flowforge import EdgeDefinition, NodeDefinition, NodeType, WorkflowDefinition

workflow = WorkflowDefinition(
    id="hello-flow",
    name="Hello Flow",
    nodes=(
        NodeDefinition(id="start", type=NodeType.TRIGGER, name="Manual trigger"),
        NodeDefinition(
            id="notify",
            type=NodeType.ACTION,
            name="Send notification",
            config={"channel": "ops", "retries": 2},
        ),
    ),
    edges=(EdgeDefinition(source="start", target="notify"),),
)

print(workflow.topological_sort())  # ('start', 'notify')
print(workflow.entry_nodes, workflow.exit_nodes)

payload = workflow.to_dict()
assert WorkflowDefinition.from_dict(payload) == workflow
PY
```

以可编辑模式安装及按需启用可选 extras（当前核心运行不需要）：

```bash
python3 -m pip install -e .
python3 -m pip install -e ".[api,db,redis]"
```

## 执行引擎示例

节点处理器按 `NodeType` 注册。处理器接收 `ExecutionContext`，可返回任意
输出值或显式 `NodeResult`；返回 `NodeResult.skip(...)` 会跳过该节点并向
下游传播，汇合节点只有在所有上游都跳过时才跳过。上游成功节点的输出会
汇聚为 `context.node_inputs`，完整历史成功输出可通过
`context.node_outputs` 或安全模板 `{{nodes.<id>.output.<field>}}` 访问，
解析过程不使用 `eval`。

```python
import json

from flowforge import (
    EdgeDefinition,
    HandlerRegistry,
    NodeDefinition,
    NodeResult,
    NodeType,
    RetryPolicy,
    WorkflowDefinition,
    WorkflowRunner,
)

workflow = WorkflowDefinition(
    id="order-sync",
    name="Order Sync",
    nodes=(
        NodeDefinition(id="fetch", type=NodeType.TRIGGER),
        NodeDefinition(id="check", type=NodeType.CONDITION),
        NodeDefinition(
            id="notify",
            type=NodeType.ACTION,
            config={"message": "order {{nodes.check.output.order_id}} ready"},
        ),
    ),
    edges=(
        EdgeDefinition(source="fetch", target="check"),
        EdgeDefinition(source="check", target="notify"),
    ),
)

registry = HandlerRegistry()
registry.register(NodeType.TRIGGER, lambda context: {"orders": context.inputs["orders"]})
registry.register(
    NodeType.CONDITION,
    lambda context: (
        NodeResult.skip("no orders")
        if not context.node_inputs["fetch"]["orders"]
        else {"order_id": context.node_inputs["fetch"]["orders"][0]}
    ),
)
registry.register(NodeType.ACTION, lambda context: {"sent": context.config["message"]})

events = []
runner = WorkflowRunner(
    registry,
    failure_policy="continue-on-error",  # 或 "fail-fast"
    retry_policy=RetryPolicy(
        max_attempts=3,
        initial_delay=0.1,
        multiplier=2.0,
        max_delay=2.0,
        jitter=0.2,
    ),
    timeout=30.0,
    observers=[events.append],
)

run = runner.run(workflow, {"orders": ["ord-1001"]}, run_id="sync-2026-01-01")
print(run.status, run.run_id)  # succeeded sync-2026-01-01
print(run.node_runs["notify"].idempotency_key)  # order-sync:sync-2026-01-01:notify
print([event.event_type.value for event in events])
print(json.dumps(run.to_dict(), ensure_ascii=False)[:120])
```

`idempotency_key` 的生成规则为 `<workflow_id>:<run_id>:<node_id>`，重试共享
同一个键；未传入 `run_id` 时 Runner 自动生成唯一 ID。`WorkflowRun` 与
`NodeRun` 记录状态、起止时间、耗时、尝试次数、输入输出及结构化错误，
并可完整 `to_dict()` 序列化。同步执行下超时通过可注入时钟检查，至少保证
节点前后与重试等待期间不会越过 deadline。

### 检查点与恢复

`CheckpointedWorkflowRunner` 包装现有 `WorkflowRunner`，在运行开始、每个节点
完成及运行结束时保存带 SHA-256 校验和的不可变检查点。`InMemoryCheckpointStore`
适合测试，`FileCheckpointStore` 以原子写入方式将 JSON 文件保存在指定目录；
篡改、损坏或工作流/版本/节点布局不匹配的检查点会被拒绝。

```python
from flowforge import (
    CheckpointedWorkflowRunner,
    FileCheckpointStore,
    WorkflowRunner,
)

store = FileCheckpointStore("./checkpoints")
runner = CheckpointedWorkflowRunner(WorkflowRunner(registry), store)

# 运行中断或失败后，已完成节点会被跳过，其余节点继续执行。
run = runner.resume(workflow, run_id="sync-2026-01-01")
print(runner.last_checkpoint.phase, run.status)
```

`resume()` 会复用检查点中记录的输入与节点输出；仅在 `run()` 时未完成或失败的
节点会重新执行。已完成的运行再次恢复时直接返回原结果，不会重复调用处理器。

## 内置节点库

`NodeType` 仍是触发、动作、条件、循环、延迟、子流程的高层分类；内置节点在
`config.kind` 中指定具体实现。使用 `register_builtin_nodes(registry)` 可一次注册
全部内置节点。测试可注入 `sleep_fn`、`transport`、`email_transport` 或 `opener`，不会发起真实网络请求。

| NodeType | kind | 说明 | 关键配置 |
|---|---|---|---|
| `trigger` | `manual` | 将运行输入深拷贝后透传 | 无 |
| `action` | `set_fields` | 字段映射、常量与安全模板引用 | `fields`、`mode`（`replace`/`merge`）、`source`、`unresolved` |
| `action` | `transform` | `set_fields` 的等价别名 | `fields` 或 `mapping` |
| `action` | `json_transform` | 安全 JSON 路径提取、过滤、重命名与投影 | `source`、`extract`、`filter`、`rename`、`output` |
| `action` | `filter_rows` | 按白名单比较过滤行（`all`/`any`），最多 100000 行 | `source`、`conditions`、`match` |
| `action` | `sort_rows` | 多键稳定排序，支持降序与 `nulls` 首尾放置，深拷贝输入 | `source`、`keys`、`nulls` |
| `action` | `group_aggregate` | 按首次出现顺序分组并计算 `count`/`sum`/`avg`/`min`/`max` | `source`、`group_by`、`aggregates` |
| `action` | `dedupe_rows` | 按字段或整行 JSON 规范化去重，支持保留首/末条 | `source`、`keys`、`keep` |
| `action` | `csv_parse` | 解析 CSV，支持表头、类型推断与错误行策略 | `text`、`delimiter`、`has_header`、`headers`、`infer_types`、`on_error` |
| `action` | `csv_format` | 将对象或数组行格式化为 CSV | `rows`、`delimiter`、`headers`、`include_header` |
| `condition` | `if` | 白名单比较；默认假分支返回 `NodeResult.skip("condition_false")` | `source`/`field`、`operator`、`value`、`checks`、`combine`、`skip_on_false` |
| `loop` | `for_each` | 对列表逐项执行简单字段提取/映射并汇总 | `items`、`fields`/`mapping`/`extract`、`max_items`（默认 1000，最大 10000） |
| `delay` | `wait` | 等待指定秒数，校验非负且不超过上限（默认 300 秒） | `seconds` |
| `action` | `http_request` | 标准库 `urllib` HTTP(S) 请求、状态码与 JSON/文本解析 | `method`、`url`、`headers`、`body`/`json_body`、`timeout`、`response`、`raise_for_status`、`allow_private` |
| `action` | `webhook_notify` | POST JSON Webhook，支持模板、自定义头、HMAC-SHA256 签名与注入 `transport` | `url`（必填）、`payload`、`headers`、`timeout`、`raise_for_status`、`hmac_secret`、`hmac_header`、`allow_private` |
| `action` | `slack_notify` | 构造并发送 Slack 兼容消息（`text` 与 `blocks` 子集） | `url`、`text`/`message`、`blocks`、`headers`、`timeout`、`hmac_secret` |
| `action` | `chat_webhook` | 通用聊天 Webhook：Slack、飞书/Lark、钉钉兼容 payload；钉钉可选 URL 加签 | `provider`、`url`、`text`/`message`、`blocks`、`msg_type`、`secret`、`hmac_secret` |
| `action` | `file_read` | 读取 `file_root` 内文件，支持 UTF-8/base64，超限报错不截断 | `path`、`encoding`、`max_bytes`（默认 1MiB，最大 10MiB） |
| `action` | `file_write` | 原子写入 `file_root` 内文件（同目录临时文件 + `os.replace`） | `path`、`content`、`encoding`、`overwrite`、`create_parents`（上限 10MiB） |
| `action` | `file_list` | 列出 `file_root` 内条目，支持 `fnmatch`、递归与截断标记 | `path`、`pattern`、`recursive`、`max_entries`（默认 1000，最大 10000） |
| `action` | `send_email` | 标准库 `smtplib` 发送文本/HTML 邮件，经可注入 `EmailTransport` 发出 | `from`、`to`（字符串或列表）、`cc`、`subject`、`text`/`html`、`reply_to` |
| `action` | `sub_workflow` | 同步执行已注册子工作流，复用同一 `HandlerRegistry`，带环与深度保护 | `workflow_id`（必填，支持模板）、`input`、`output_field` |
| `condition` | `switch` | 按顺序求值多路分支，输出首个命中的 `branch` 与深拷贝 `data` | `cases`（`{name, conditions, match?}`，最多 50）、`match`、`default`、`source`、`skip_on_no_match` |

多路分支 `switch` 复用 `condition/if` 的白名单运算符与 `source` 语义：按 `cases`
顺序求值（每 case 的 `conditions` 以 `match=all/any` 组合，可逐 case 覆盖），首个
命中输出 `branch`/`matched=true`/`case_index` 与深拷贝的 `data`；无命中时走
`default` 分支名（`matched=false`），未设 `default` 则 `branch=null`，或以
`skip_on_no_match=true` 跳过下游。Runner 的跳过传播是二值的，因此各分支路径用
下游 `condition/if` 检查 `branch` 字段来门控（例如 `field=branch, operator=eq,
value=vip`），不改变现有跳过语义。

集合节点（`filter_rows`、`sort_rows`、`group_aggregate`、`dedupe_rows`）统一要求
`source` 解析后为列表，最多 100000 行，所有输出与输入深拷贝隔离，字段支持
`paths.py` 点路径（含数组索引），配置字符串沿用模板/引用解析。`filter_rows` 的
`conditions` 复用 `condition/if` 白名单运算符与缺失字段语义：缺失字段对 `exists`
视为不存在、对 `is_null` 为真，其余比较按 `None` 处理（例如 `ne` 为真、关系比较
不匹配）。`sort_rows` 将缺失字段与 `null` 同等处理，默认 `nulls=last`；类型不可
比较时抛出带字段的结构化错误。`group_aggregate` 按首次出现顺序输出分组，数值聚合
忽略缺失/`null` 值并拒绝 `bool` 与其它非数值；无有效数值时 `sum` 为 `0`，
`avg`/`min`/`max` 为 `None`，`avg` 使用确定性 `float` 计算。`dedupe_rows` 缺省按
整行去重，嵌套对象/数组使用排序键后的规范化 JSON 作为键；`keep=last` 保留每条键
最后一次出现的行并维持其在原输入中的相对顺序。

文件节点的安全模型：文件根目录必须由宿主通过
`register_builtin_nodes(registry, file_root=...)` 显式注入；未注入时节点仍可注册，
但执行会抛出 `NodeConfigError`，绝不回退到当前目录或任意绝对路径。所有 `path`
（支持既有模板/引用解析）必须位于 `file_root` 内，绝对路径、`..` 穿越以及
`resolve()` 后逃逸的符号链接都会被拒绝；`file_list` 不跟随符号链接。
`file_write` 使用同目录临时文件和 `os.replace` 完成原子替换，默认禁止覆盖既有文件，
且需要显式启用 `create_parents` 才会创建父目录。

邮件节点的安全模型：邮件发送通过六边形端口 `EmailTransport.send(message)` 完成，
`register_builtin_nodes(registry, email_transport=...)` 必须显式注入实现；未注入时
节点仍可注册但执行抛出 `NodeConfigError`，不会默认连接任何 SMTP 服务器。内置
`SmtpTransport(host, port, username, password, use_tls=..., use_ssl=..., timeout=...)`
使用标准库 `smtplib` 与 `email.message.EmailMessage`，支持 STARTTLS/SSL 和超时；
密码仅经构造注入，不会出现在 `repr`、日志、节点输出或错误详情中。`from`、`to`、
`cc`、`subject`、`text`、`html`、`reply_to` 均支持既有模板/引用解析；严格校验邮箱
格式并拒绝含换行/控制字符的 header 注入，收件人（`to` + `cc`）上限 50、subject
上限 998 字符、正文总大小上限 1MiB。成功输出 `message_id`、`recipients` 计数与
`subject`；transport/SMTP 异常统一包装为 `NodeExecutionError`，仅保留失败类别。

子流程节点的六边形端口：`register_builtin_nodes(registry, subworkflow_resolver=...,
max_subworkflow_depth=5)` 必须注入 `SubWorkflowResolver`（内置
`InMemoryWorkflowResolver` 提供 `register`/`get`，重复注册报错）；未注入时节点仍可
注册但执行抛出 `NodeConfigError`。`sub_workflow` 在父节点内同步复用同一
`HandlerRegistry` 与 `WorkflowRunner`：`workflow_id` 必填并支持模板；`input` 是
“目标字段 -> 常量/路径/模板”映射，缺省时把父节点输入整体作为子流程输入；
`output_field` 可选，缺省使用 `output`。节点输出包含 `child_run_id`、`workflow_id`、
`status` 与深拷贝隔离的子流程最终输出（单一出口节点取其输出，多出口节点按节点 ID
映射）。调用链中出现重复 `workflow_id` 时抛出带 `call_chain` 的结构化环错误；嵌套
深度超过 `max_subworkflow_depth`（默认 5，上限 20）时抛出结构化错误；子流程失败包装
为 `NodeExecutionError`，详情仅含子 `run_id`、失败节点与错误摘要，不包含节点配置值。

`condition/if` 的运算符白名单：`eq`、`ne`、`gt`、`gte`、`lt`、`lte`、
`contains`、`not_contains`、`starts_with`、`ends_with`、`in`、`not_in`、
`exists`、`is_null`、`truthy`、`falsy`、`matches`。条件成立时输出
`{"branch": "true", "matched": true, ...}`；条件不成立且 `skip_on_false=true`
（默认）时返回 `NodeResult.skip("condition_false")`，Runner 会按既有跳过机制标记
该节点并向下游传播 `upstream_skipped`，因此适合用单一 `if` 节点在其后门控分支。
若需要显式输出 `branch="false"` 继续执行，可设置 `skip_on_false=false`。

节点目录元数据可通过 `node_catalog()` 获取，每个条目包含 `key`、`node_type`、
`kind`、`description` 与简化的 `config_schema`，便于后续插件 SDK 和前端节点面板使用：

```python
from flowforge import HandlerRegistry, node_catalog, register_builtin_nodes

registry = register_builtin_nodes(HandlerRegistry())
print(registry.registered_kinds)
print([spec.to_dict() for spec in node_catalog()][:3])
```

### 内置节点示例

下面的工作流先过滤订单，再映射字段并按条件决定是否继续。HTTP 节点示例通过注入
`transport` 演示离线测试（生产环境省略 `transport` 即可使用标准库 `urllib`）：

```python
from flowforge import (
    EdgeDefinition,
    HandlerRegistry,
    NodeDefinition,
    WorkflowDefinition,
    WorkflowRunner,
    register_builtin_nodes,
)


class FakeResponse:
    status = 200
    headers = {"Content-Type": "application/json"}

    def read(self, amt=None):
        return b'{"total": 2}'

    def close(self):
        pass


registry = register_builtin_nodes(
    HandlerRegistry(),
    transport=lambda request, timeout: FakeResponse(),
    sleep_fn=lambda seconds: None,
)

workflow = WorkflowDefinition(
    id="order-pipeline",
    nodes=(
        NodeDefinition(id="start", type="trigger", config={"kind": "manual"}),
        NodeDefinition(
            id="filter",
            type="action",
            config={
                "kind": "json_transform",
                "source": "{{inputs.data}}",
                "extract": "orders",
                "filter": [{"field": "status", "op": "eq", "value": "paid"}],
                "rename": {"id": "order_id"},
            },
        ),
        NodeDefinition(
            id="fetch",
            type="action",
            config={
                "kind": "http_request",
                "url": "https://api.example.com/summary",
                "response": "json",
                "timeout": 5,
            },
        ),
        NodeDefinition(
            id="check",
            type="condition",
            config={
                "kind": "if",
                "source": "{{node_inputs.fetch.body}}",
                "field": "total",
                "operator": "gte",
                "value": 1,
            },
        ),
        NodeDefinition(
            id="notify",
            type="action",
            config={
                "kind": "set_fields",
                "fields": {"message": "processed {{nodes.filter.output.0.order_id}}"},
            },
        ),
    ),
    edges=(
        EdgeDefinition(source="start", target="filter"),
        EdgeDefinition(source="filter", target="fetch"),
        EdgeDefinition(source="fetch", target="check"),
        EdgeDefinition(source="check", target="notify"),
    ),
)

run = WorkflowRunner(registry).run(
    workflow,
    {"data": {"orders": [{"id": "o-1", "status": "paid"}]}},
)
print(run.status, run.outputs["notify"])
```

`http_request` 默认仅允许公网 HTTP(S) 目标，拒绝回环、私网、链路本地、保留地址、
`localhost` 与常见本地后缀，并拒绝 URL 内嵌凭据；如需访问内网可显式设置
`allow_private=true`。非 2xx 默认抛出结构化 `HttpStatusError`（`details` 包含
状态码、截断响应体与脱敏后的头），设置 `raise_for_status=false` 则返回
`{"ok": false, "status": ...}`。错误日志与异常详情会移除 URL 用户信息、查询串及
`Authorization`/`Cookie`/`Set-Cookie` 等敏感头，避免把密钥写入日志。

通知节点沿用相同的公网目标校验（拒绝 `169.254.169.254` 等元数据/私网地址与
非 HTTP(S) 协议），并支持通过构造参数或 `register_builtin_nodes(transport=...)`
注入测试 transport。`webhook_notify` 默认以 `X-Webhook-Signature: sha256=<hex>`
对请求体计算 HMAC；`slack_notify`/`chat_webhook` 复用同一发送与脱敏链路，
`chat_webhook` 的 `provider` 可选 `generic`、`slack`、`feishu`/`lark` 或
`dingtalk`，钉钉设置 `secret` 时自动追加 `timestamp` 与 `sign` 查询参数。
消息与 payload 支持 `{{path}}` 输入模板、`{{path|默认值}}` 缺省值语法；缺失变量
默认抛出 `TemplateResolutionError`。调试/错误日志会隐藏 URL 路径与查询串、
签名头及 `authorization`、`token`、`secret` 等敏感字段。

## 持久化与密钥

`flowforge.persistence` 提供零第三方依赖的仓储、Outbox 与密钥保险库端口。内存实现适合测试与单进程运行；SQLite 实现支持文件路径或 `:memory:`，定义与运行记录以 JSON 列保存，并通过 `schema_migrations` 表管理建表迁移。`save` 返回递增的存储版本，传入 `expected_version` 可在并发更新时触发结构化 `VersionConflictError`。

```python
from datetime import datetime, timezone

from flowforge import (
    EnvSecretVault,
    OutboxEvent,
    RunStatus,
    SQLiteStore,
    WorkflowDefinition,
    WorkflowRun,
    resolve_config_secrets,
)

workflow = WorkflowDefinition(id="orders")

with SQLiteStore("flowforge.sqlite3") as store:
    v1 = store.workflows.save(workflow)  # 新建版本为 1
    v2 = store.workflows.save(workflow, expected_version=v1)  # 更新版本为 2

    run = WorkflowRun(
        run_id="run-1",
        workflow_id=workflow.id,
        status=RunStatus.RUNNING,
        started_at=datetime.now(timezone.utc),
    )
    event = OutboxEvent(
        id="evt-1",
        aggregate="run",
        event_type="run.started",
        payload={"run_id": run.run_id},
    )
    # 运行记录与 outbox 事件在同一事务中提交；任一步失败会整体回滚
    store.save_run_with_events(run, [event])

    claimed = store.outbox.claim(limit=10)
    if claimed:
        store.outbox.mark_published(claimed[0].id)
        # 或 mark_failed(...) 写入指数退避的 next_attempt_at，租约到期后可重新 claim
```

`claim` 会原子地递增 `attempts` 并写入租约；`mark_failed` 使用 `base_delay * 2 ** (attempts - 1)`（受 `max_delay` 上限约束）计算 `next_attempt_at`。`SQLiteStore.transaction()` 可用于组合多个仓储操作，异常时整体回滚；`SQLiteRunRepository.save_run_with_events(...)` 单独使用时同样保证运行与事件原子提交。

### 通用 DB-API 2.0 SQL 适配器

`flowforge.persistence.dbapi` 提供不绑定具体驱动的 PEP 249 适配器：向 `DBAPIStore` 或
`DBAPIDatabase` 注入一个返回 DB-API connection 的 callable，即可复用同一套
`WorkflowRepository`、`RunRepository` 与 `OutboxStore` 实现。适配器幂等创建
`workflows`、`runs`、`outbox_events` 表及查询索引，以文本保存 JSON 载荷，通过
`commit`/`rollback` 管理事务并在 `close()` 时关闭连接。默认 `paramstyle="?"`
适配 SQLite，PostgreSQL 驱动可传入 `paramstyle="%s"` 或 `paramstyle="format"`。

```python
import sqlite3

from flowforge import DBAPIStore, RunStatus, WorkflowDefinition, WorkflowRun

workflow = WorkflowDefinition(id="orders")
run = WorkflowRun(run_id="run-1", workflow_id=workflow.id, status=RunStatus.RUNNING)

with DBAPIStore(lambda: sqlite3.connect("flowforge.sqlite3")) as store:
    version = store.workflows.save(workflow)  # 版本 1
    store.runs.save(run)
    store.outbox.enqueue("run", "run.completed", {"run_id": run.run_id})
    for event in store.outbox.claim(limit=10, lease_seconds=60):
        # 业务投递成功后调用 ack；失败时调用 mark_failed 写入指数退避
        store.outbox.ack(event.id)
```

若多个线程共享同一个 SQLite 内存连接，连接工厂应传入 `check_same_thread=False`；
适配器会用实例级锁串行化访问，也可为每个线程/进程创建独立的 `DBAPIStore`。

PostgreSQL 只需替换连接工厂与参数风格（驱动由部署环境按需安装，核心引擎不导入驱动）：

```python
import psycopg
from flowforge import DBAPIStore, WorkflowDefinition

workflow = WorkflowDefinition(id="orders")

with DBAPIStore(
    lambda: psycopg.connect("postgresql://flowforge@localhost/flowforge"),
    paramstyle="%s",
) as store:
    store.workflows.save(workflow)
```

`DBAPIStore.transaction()` 支持嵌套加入外层事务，未捕获异常会整体回滚；`save()` 与
`delete()` 通过 `version` 列执行乐观并发校验并抛出 `VersionConflictError`。
`DBAPIOutbox.claim()` 在事务内使用带 `attempts` 与 `next_attempt_at` 条件的原子更新，
只有成功更新租约的 worker 会获得事件，避免并发重复投递；`mark_published()`/`ack()`
确认投递，`mark_failed()` 按指数退避安排下次重试。

节点配置中的 `secret://name` 引用通过 `SecretVault` 解析。`EnvSecretVault` 默认按引用名读取环境变量，也可传入 `prefix="FLOWFORGE_SECRET_"`；`InMemorySecretVault` 仅用于测试。密钥值不会出现在异常、`repr` 或错误详情中：

```python
vault = EnvSecretVault()  # 读取环境变量 API_TOKEN
config = resolve_config_secrets(
    {"headers": {"Authorization": "Bearer secret://API_TOKEN"}},
    vault,
)
# 仅完整字符串 "secret://name" 会被解析；嵌入文本中的引用保持原样
```

## 凭据管理与密钥轮换

`flowforge.credentials` 在 `SecretVault` 之上管理结构化凭据元数据与密文值，内置 `api_key`、`basic_auth`、`oauth2_client` 与 `custom` 类型，并按字段 schema 校验必填项、长度、格式及未知字段；`custom` 可通过 `CredentialFieldSchema` 注入自定义 schema。凭据版本内容按 `flowforge.credential.<name>.v<version>` 写入 vault，仓储只保存不含密文的元数据。工作流节点参数中的 `{{credential:name.field}}` 在运行时递归解析，且异常、`repr`、审计事件和日志脱敏辅助函数都不会包含明文值。

```python
from datetime import timedelta

from flowforge import (
    CredentialService,
    CredentialType,
    InMemoryAuditLog,
    InMemorySecretVault,
)

vault = InMemorySecretVault()  # 生产环境可注入任意可写 SecretVault 适配器
audit = InMemoryAuditLog()
service = CredentialService(vault, audit_log=audit)

service.create(
    "payments",
    CredentialType.API_KEY,
    {"api_key": "sk-live-example", "header_name": "X-API-Key"},
    expires_at=None,
)
params = service.resolve_parameters(
    {"headers": {"X-API-Key": "{{credential:payments.api_key}}"}}
)

# 轮换后新版本立即生效，旧版本在宽限期内仍可由显式版本或双密钥接口使用
service.rotate("payments", {"api_key": "sk-rotated-example"}, grace_period=timedelta(hours=24))
current, previous = service.resolve_dual_key("payments")
service.complete_rotation("payments")  # 结束过渡期并删除旧版本密文

due = service.expiring(within=timedelta(days=7))  # 即将过期凭据提醒查询
safe_log = service.redact(params, secrets=[current["api_key"], previous["api_key"]])
```

轮换会写入 `credential.rotated` 审计事件（以及结束过渡期的 `credential.rotation_completed`），元数据只包含版本号与字段名，不含任何密钥值。`InMemoryCredentialRepository` 可作为测试用元数据仓储；对接外部存储时实现 `CredentialRepository` 协议并依赖注入即可。

## 工作流差异与版本管理

`workflow_diff` 提供两个 `WorkflowDefinition` 的结构化差异：工作流元数据、节点增删、节点字段及嵌套 `dict`/`list` 参数变化、边增删。结果对象 `WorkflowDiff` 不可变，可转为 JSON 字典或人读文本；`password`、`secret`、`token`、`api_key` 等敏感键默认脱敏为 `"***"`。

`versioning` 提供 `WorkflowVersionStore` 协议和线程安全的内存实现 `InMemoryWorkflowVersionStore`。每次 `save` 生成按工作流递增的版本号与规范化 JSON 的 SHA-256；历史不会被修改，`rollback` 会追加一个恢复旧内容的新版本，`diff` 可直接比较任意两个版本。

```python
from flowforge import (
    InMemoryWorkflowVersionStore,
    WorkflowDefinition,
    diff_workflows,
    format_workflow_diff,
)

store = InMemoryWorkflowVersionStore()
v1 = store.save(WorkflowDefinition(id="orders"))
v2 = store.save(WorkflowDefinition(id="orders", name="订单处理"))

diff = store.diff("orders", v1.version, v2.version)
print(format_workflow_diff(diff))
restored = store.rollback("orders", v1.version)  # 生成版本 3，计入新版本
```

## 应用服务与 HTTP API

`flowforge.app` 提供应用服务与 WSGI 适配器，公共 API 同时从 `flowforge` 顶层导出。`WorkflowService` 注入工作流/运行仓储、`WorkflowRunner` 与 `HandlerRegistry`，统一将领域错误映射为结构化应用错误：`NotFoundError` → HTTP 404、`ConflictError` → HTTP 409、`ValidationError` → HTTP 422。

```python
from flowforge import (
    HandlerRegistry,
    SQLiteStore,
    WorkflowRunner,
    WorkflowService,
    create_wsgi_app,
    register_builtin_nodes,
)

registry = register_builtin_nodes(HandlerRegistry())
runner = WorkflowRunner(registry)
with SQLiteStore("flowforge.sqlite3") as store:
    service = WorkflowService(store, runner, registry)
    app = create_wsgi_app(service, api_key="replace-me")  # 传 None 可关闭鉴权
```

`create_wsgi_app(service, api_key=None, max_body_bytes=1_048_576)` 暴露以下 REST JSON 路由：

| 方法与路径 | 说明 |
|---|---|
| `GET /health` | 健康检查，不受 API Key 保护 |
| `GET /api/v1/nodes` | 内置节点目录 |
| `POST /api/v1/workflows` | 创建并校验工作流，成功返回 201 |
| `GET /api/v1/workflows` | 工作流分页列表，支持 `limit`、`offset` |
| `GET /api/v1/workflows/{id}` | 获取工作流 |
| `PUT /api/v1/workflows/{id}` | 更新工作流；可选 `If-Match: "<version>"` 做乐观并发校验 |
| `DELETE /api/v1/workflows/{id}` | 删除工作流，成功返回 204 |
| `POST /api/v1/workflows/{id}/runs` | 同步触发运行，保存 `WorkflowRun` 与 Outbox 事件，返回 201 |
| `GET /api/v1/runs` | 运行记录分页列表，支持 `workflow_id`、`status`、`started_after`、`started_before`、`finished_after`、`finished_before`、`limit`、`offset` |
| `GET /api/v1/runs/{id}` | 获取运行记录 |
| `POST /api/v1/schedules` | 创建并校验 cron 调度，成功返回 201；cron/时区非法返回 400 |
| `GET /api/v1/schedules` | 调度分页列表，支持 `limit`、`offset` |
| `GET /api/v1/schedules/{id}` | 获取调度 |
| `POST /api/v1/schedules/{id}/enable` | 启用调度 |
| `POST /api/v1/schedules/{id}/disable` | 禁用调度 |
| `DELETE /api/v1/schedules/{id}` | 删除调度，成功返回 204 |
| `GET /api/v1/schedules/{id}/next-run` | 查询下次触发时间（UTC ISO-8601，禁用时为 `null`）；可选 `now` |
| `POST /api/v1/webhooks` | 注册 Webhook endpoint，返回 201；响应与错误绝不回显 `secret` |
| `GET /api/v1/webhooks` | Webhook endpoint 分页列表（不含 `secret`） |
| `POST /webhooks/{endpoint_id}` | 接收 Webhook（HMAC 验签，不受 API Key 保护），入队成功返回 202 |
| `POST /api/v1/workflows/{id}/trigger` | 手动触发工作流入队，返回 202 与 `request_id` |
| `GET /api/v1/queue/stats` | 查询运行队列统计（`queued`/`running`/`dead`） |

除 `/health` 与 `/webhooks/{endpoint_id}` 外，配置 `api_key` 后所有请求需携带 `X-API-Key: <key>` 或 `Authorization: Bearer <key>`。服务端使用 `hmac.compare_digest` 比较，未授权响应固定为 401，不回显请求或配置中的密钥。Webhook 接收路由使用 endpoint 自身的 HMAC 密钥验签。请求体超过 `max_body_bytes` 返回 413；非法 JSON 返回 400；请求体不是对象返回 422。错误响应格式统一：

```json
{
  "error": {
    "code": "NOT_FOUND",
    "message": "Workflow 'missing' was not found",
    "details": {"resource": "workflow", "id": "missing"}
  }
}
```

触发运行时可传包装对象（推荐）或直接传输入对象：

```bash
curl -X POST http://127.0.0.1:8000/api/v1/workflows/orders/runs \
  -H "X-API-Key: $FLOWFORGE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"inputs": {"name": "Ada"}, "run_id": "run-2026-01-01"}'
```

如果环境已安装可选 `api` extra，也可将 WSGI 应用挂载到 FastAPI，而核心包不会导入 FastAPI：

```python
from fastapi import FastAPI
from starlette.middleware.wsgi import WSGIMiddleware

app = FastAPI()
app.mount("/", WSGIMiddleware(create_wsgi_app(service)))
```

### 运行监控仪表盘

`flowforge.app.dashboard` 提供 v0.5 前端第一步：零构建运行监控仪表盘。页面由模块内置
HTML/CSS/JS 组成，不依赖 CDN 或构建工具，通过现有 REST API 展示健康状态、工作流列表、
最近运行及状态、节点级运行详情（状态、尝试次数、耗时与错误），并支持搜索、状态筛选、
自动刷新与暂停/恢复。服务端配置值经 HTML 转义，浏览器端仅使用 `textContent` 渲染动态
内容；`/dashboard` 与 `/dashboard/assets/*` 响应均附带 `default-src 'none'` 的严格
`Content-Security-Policy`。

```python
from wsgiref.simple_server import make_server

from flowforge import DashboardConfig, create_wsgi_app, mount_dashboard

api_app = create_wsgi_app(service, api_key=None)  # 本地演示；生产环境由外层网关鉴权
config = DashboardConfig(
    title="FlowForge Operations",
    api_base="/api/v1",
    refresh_interval_seconds=10,
)
application = mount_dashboard(api_app, config)

with make_server("127.0.0.1", 8000, application) as server:
    server.serve_forever()
```

- `GET /dashboard`（以及 `/dashboard/`）返回仪表盘页面；`GET /dashboard/assets/dashboard.css`
  与 `GET /dashboard/assets/dashboard.js` 返回本地静态资源，其他路径原样委托给被包装的
  WSGI 应用。
- `DashboardConfig` 的默认值为 `api_base="/api/v1"`、
  `refresh_interval_seconds=15`、`title="FlowForge Dashboard"`。`api_base` 支持同源路径或
  `http(s)://` 绝对 API 地址，拒绝凭据、查询串、片段与点路径；绝对 API 地址的源会自动加入
  CSP `connect-src`。刷新间隔范围为 `1..3600` 秒，标题最长 160 字符且拒绝控制字符。
- 若 REST API 开启 API Key，仪表盘不会将长期密钥嵌入 HTML/JS；生产部署应通过反向代理或
  统一登录网关为同源 API 请求注入鉴权头，或在外层完成访问控制。

## 调度与触发（v0.2）

`flowforge.scheduling` 提供标准五字段 cron 解析、时区求值、misfire 策略与每调度并发控制；`flowforge.triggers` 提供 Webhook 验签、手动触发规范化、优先级运行队列与幂等去重。应用层通过 `WorkflowService` 将调度/触发统一入队到 `RunQueue`，WSGI 路由只做参数解析与 HTTP 映射，全部使用标准库实现。

### 定时调度

`POST /api/v1/schedules` 创建调度，字段包括 `schedule_id`（可选，缺省自动生成）、`workflow_id`、`cron`、`timezone`（默认 `UTC`）、`enabled`（默认 `true`）、`misfire_policy`（`skip`/`fire_once`/`fire_all`，默认 `skip`）与 `max_concurrent`（默认 `1`）。cron 在 `timezone` 指定的 IANA 时区本地壁钟上求值，下次触发时间统一转换为 UTC：

```bash
curl -X POST http://127.0.0.1:8000/api/v1/schedules \
  -H "X-API-Key: $FLOWFORGE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "schedule_id": "orders-weekday-morning",
    "workflow_id": "orders",
    "cron": "0 9 * * MON-FRI",
    "timezone": "Asia/Shanghai",
    "misfire_policy": "fire_once",
    "max_concurrent": 2
  }'

curl "http://127.0.0.1:8000/api/v1/schedules/orders-weekday-morning/next-run?now=2026-01-01T00:00:00Z" \
  -H "X-API-Key: $FLOWFORGE_API_KEY"
```

常用 cron 示例（`minute hour day-of-month month day-of-week`）：

| 表达式 | 含义 |
|---|---|
| `*/5 * * * *` | 每 5 分钟 |
| `0 9 * * MON-FRI` | 工作日 09:00 |
| `30 2 1 * *` | 每月 1 日 02:30 |
| `0 0 1 JAN *` | 每年 1 月 1 日 00:00 |

创建时校验 cron 与时区；非法表达式返回 HTTP 400 `CRON_PARSE_ERROR`（`details.reason` 说明原因，如字段越界或字段数量错误），非法时区返回 HTTP 400 `INVALID_TIMEZONE`（`details.timezone`）。重复 `schedule_id` 返回 409，启用/禁用/删除/查询不存在的调度返回 404。`GET /api/v1/schedules/{id}/next-run` 对禁用调度返回 `next_run: null`。

Misfire 策略作用于半开窗口 `(last_tick, now]`：

- `skip`（默认）：窗口内错过多次触发时全部跳过，仅在恰好一次触发时补发。
- `fire_once`：窗口内错过多次时只补发最近一次。
- `fire_all`：按时间顺序补发窗口内所有错过触发，最多 `max_misfires` 次（默认 100）。

调度器为每次触发生成确定性幂等键 `schedule:{schedule_id}:{scheduled_for}`；`WorkflowService.enqueue_due_schedules(now=..., last_tick=...)` 通过 `Scheduler.due_schedules()` 计算到期事件，经 `from_trigger_event()` 转为 `RunRequest` 入队，因此同一调度时间重复处理也会被队列幂等去重。

### Webhook 触发

先注册 endpoint，再让外部系统向 `POST /webhooks/{endpoint_id}` 投递事件。注册接口支持 `endpoint_id`、`workflow_id`、`secret`、`enabled`、`allowed_methods`（默认 `["POST"]`）、`max_payload_bytes`（默认 1 MiB）与 `require_signature`（默认 `true`）：

```bash
curl -X POST http://127.0.0.1:8000/api/v1/webhooks \
  -H "X-API-Key: $FLOWFORGE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"endpoint_id": "orders-hook", "workflow_id": "orders", "secret": "replace-me"}'
```

`secret` 只用于验签，仅保存在内存中，`repr`、注册/列表响应与错误信息均不回显 `secret`。Webhook 接收路由不受 API Key 保护，而是由 endpoint 的 HMAC 密钥鉴权。

签名算法（HMAC-SHA256）：

- 签名头：`X-Webhook-Signature: sha256=<hex>`（大小写不敏感，同时兼容 `Webhook-Signature`、`X-FlowForge-Signature`、`X-Hub-Signature-256` 等别名）。
- 时间戳头：`X-Webhook-Timestamp`（可选，Unix 秒或带时区的 ISO-8601；若提供则参与签名并校验重放窗口，默认容差 300 秒）。
- 若提供时间戳：`signed_content = timestamp + "." + raw_body`；否则 `signed_content = raw_body`。
- `hex = HMAC-SHA256(key=secret.encode("utf-8"), msg=signed_content).hexdigest()`，服务端使用常量时间比较。

```python
import hashlib
import hmac
import time

body = b'{"order_id":"ord-1001"}'
secret = "replace-me"
timestamp = str(int(time.time()))
digest = hmac.new(
    secret.encode("utf-8"),
    timestamp.encode("utf-8") + b"." + body,
    hashlib.sha256,
).hexdigest()
headers = {
    "Content-Type": "application/json",
    "X-Webhook-Signature": f"sha256={digest}",
    "X-Webhook-Timestamp": timestamp,
    "Idempotency-Key": "order-1001",
}
```

接收结果与错误约定：

- 验签通过并成功入队返回 202 与 `request_id`、`workflow_id`、`trigger_type`、`duplicate`、`status`。
- 幂等键优先取 `Idempotency-Key` 请求头；缺省时使用 `webhook:{endpoint_id}:{sha256(endpoint_id + "\x00" + raw_body)}`。重复幂等键（默认 5 分钟窗口）返回已有 `request_id` 并标记 `duplicate: true`，不会重复入队。
- 签名缺失/不匹配返回 401 `INVALID_SIGNATURE`，时间戳超出重放窗口返回 401 `REPLAY_ERROR`。
- endpoint 不存在返回 404 `NOT_FOUND`；已禁用返回 404 `ENDPOINT_DISABLED`。
- JSON 负载非法返回 400 `INVALID_PAYLOAD`；超过 endpoint/请求体上限返回 413；队列已满返回 503 `QUEUE_FULL`。

### 手动触发、并发与背压

`POST /api/v1/workflows/{id}/trigger` 将手动触发入队并返回 202（`request_id`、`duplicate`）。请求体可传包装对象 `{"inputs": {...}, "actor": "alice", "priority": 1, "request_id": "...", "idempotency_key": "..."}`，也可直接传输入对象；未提供 `idempotency_key` 时按 `manual:{actor}:{workflow_id}:{request_id}` 生成。`GET /api/v1/queue/stats` 返回 `{"queued": n, "running": n, "dead": n}`。

- **优先级与 FIFO**：`RunQueue` 为线程安全优先队列，`priority` 越大越先出队，同优先级保持 FIFO。
- **背压**：队列容量默认 1000（只统计等待中的请求，不含运行中请求）。满队列时 `enqueue()` 抛出 `QueueFullError`，HTTP 层返回 503 `QUEUE_FULL`；幂等检查先于容量检查，因此重复请求在队列已满时仍返回已有 `request_id`。
- **重试与死信**：`max_attempts` 默认 3；`Dispatcher` 消费失败时 `nack()` 重新入队，达到上限后进入死信列表（计入 `dead`）。
- **每调度并发**：`Schedule.max_concurrent` 由 `Scheduler.concurrency`（`ConcurrencyGuard`）以非阻塞方式控制；worker 可调用 `acquire()`，返回 `False` 表示已达到并发上限并跳过本次执行，或使用 `with scheduler.acquire_slot(schedule) as acquired:` 自动释放。不同调度之间互不影响。
- **幂等窗口**：默认 5 分钟，基于注入时钟计算；过期后的相同幂等键可再次入队。

## v0.4 鉴权、审计、API 防护与可观测性

v0.4 新增四个仅依赖标准库、可独立注入的模块；它们既可直接作为库组件使用，也可通过 `FlowForgeMiddleware` 按需接入任意 WSGI 应用（`FlowForgeWSGIApp` 自身仍保留原有的简单 `api_key` 参数，不做强制改造）：

- `flowforge.auth`：不可变 `Principal`、带 scope 校验的 API 密钥创建/校验；密钥明文只返回一次，存储仅保留加盐 PBKDF2 摘要。
- `flowforge.audit`：线程安全的内存审计日志，事件通过 SHA-256 `previous_hash` 串联。`AuditService` 提供按 actor/action/时间/结果过滤的查询分页与升降序、不抛异常的首个断裂点校验报告、JSONL 导出/导入预校验，以及按保留策略生成带 SHA-256 摘要的归档清单。
- `flowforge.apiprotection`：`TokenBucketRateLimiter` 按任意 key（如 principal ID）独立限流；`IdempotencyStore` 以 `(scope, key)` 保存处理中/已完成状态，支持 lease、TTL、响应深拷贝回放与冲突检测。
- `flowforge.observability`：`MetricsRegistry` 提供 Counter/Gauge/Histogram、label 校验、每指标基线上限与 Prometheus 文本渲染；`HealthCheckRegistry` 汇总 `healthy`/`degraded`/`unhealthy` 并隔离单个检查异常；`JsonLogFormatter` 输出单行 JSON 并递归将 `password`/`token`/`secret`/`authorization` 等敏感键替换为 `***`。

根包同时导出上述主要 API。由于 `auth` 与 `apiprotection` 都定义但含义不同的 `MAX_SCOPE_LENGTH`，根包分别以 `AUTH_MAX_SCOPE_LENGTH` 和 `APIPROTECTION_MAX_SCOPE_LENGTH` 提供别名，避免覆盖。

```python
from flowforge import (
    ApiKeyHasher,
    AuditOutcome,
    AuditRetentionPolicy,
    AuditService,
    AuditSortOrder,
    HealthCheckRegistry,
    IdempotencyState,
    IdempotencyStore,
    InMemoryApiKeyService,
    InMemoryAuditLog,
    MetricsRegistry,
    Principal,
    TokenBucketRateLimiter,
    compute_request_fingerprint,
)

# API 密钥与 scope
auth = InMemoryApiKeyService(hasher=ApiKeyHasher(iterations=100_000))
auth.set_principal(
    Principal(principal_id="user-1", name="Ada", scopes={"workflows:*", "runs:read"})
)
created = auth.create_api_key("user-1", name="ci", scopes={"workflows:read"})
principal = auth.verify_api_key(created.api_key)
principal.require_scope("workflows:read")  # 缺少 scope 时抛出 InsufficientScopeError

# 限流与幂等
limiter = TokenBucketRateLimiter(capacity=60, refill_rate=1.0)
decision = limiter.try_acquire(principal.principal_id)
fingerprint = compute_request_fingerprint("POST", "/api/v1/workflows", {"name": "orders"})
idempotency = IdempotencyStore()
begun = idempotency.begin(principal.principal_id, "create-orders", fingerprint)
if begun.state is IdempotencyState.NEW:
    assert begun.lease is not None
    idempotency.complete(
        principal.principal_id,
        "create-orders",
        begun.lease,
        201,
        {"workflow_id": "wf-1"},
    )
replay = idempotency.begin(principal.principal_id, "create-orders", fingerprint)
assert replay.state is IdempotencyState.COMPLETED

# 审计哈希链
audit = InMemoryAuditLog()
audit.append(
    principal.principal_id,
    "api_key.create",
    "api_key",
    created.key_id,
    AuditOutcome.SUCCESS,
    request_id="req-1",
    metadata={"scopes": sorted(created.metadata.scopes)},
)
audit.verify_chain()

# 审计服务：查询、校验报告、JSONL 往返与归档清单
audit_service = AuditService(audit)
page = audit_service.query(
    actor=principal.principal_id,
    outcome=AuditOutcome.SUCCESS,
    limit=50,
    sort_order=AuditSortOrder.DESCENDING,
)
report = audit_service.verify_chain()
exported = audit_service.export_jsonl()
audit_service.import_jsonl(exported.jsonl)
archive_plan = audit_service.archive(policy=AuditRetentionPolicy(retain_latest=100))
assert archive_plan.sha256 == hashlib.sha256(archive_plan.manifest.jsonl.encode()).hexdigest()

# 指标、健康检查与结构化日志
metrics = MetricsRegistry(max_series_per_metric=1000)
requests = metrics.counter(
    "flowforge_http_requests_total",
    "HTTP requests",
    label_names=("method", "status"),
)
requests.inc(labels={"method": "POST", "status": "201"})
duration = metrics.histogram(
    "flowforge_http_request_duration_seconds",
    "Request latency",
    label_names=("method",),
    buckets=(0.05, 0.1, 0.5, 1.0),
)
duration.observe(0.08, labels={"method": "POST"})
prometheus_text = metrics.render_prometheus()
snapshot = metrics.snapshot()

health = HealthCheckRegistry()
health.register("auth_store", lambda: True)
health.register("cache", lambda: {"status": "degraded", "latency_ms": 25})
report = health.run()  # report.overall == "degraded"
```

`JsonLogFormatter` 可直接挂到标准库 `logging.Handler`：

```python
import logging
from flowforge import JsonLogFormatter

handler = logging.StreamHandler()
handler.setFormatter(JsonLogFormatter())
logger = logging.getLogger("flowforge.demo")
logger.addHandler(handler)
logger.info(
    "workflow created",
    extra={"request_id": "req-1", "metadata": {"access_token": "secret"}},
)
# access_token 在单行 JSON 中输出为 "***"
```

### WSGI 鉴权与防护中间件

`FlowForgeMiddleware`（或工厂函数 `create_middleware`）将 API 密钥鉴权、scope 授权、令牌桶限流、写请求幂等和审计哈希链接入 HTTP 层，可包裹任意 WSGI 应用：

- 从 `Authorization: Bearer <key>` 或 `X-API-Key` 读取凭据；缺失、格式错误、未知、过期、撤销或主体禁用统一返回固定 401 JSON，不泄露密钥是否存在；scope 不足返回 403，未映射路由默认失败关闭（可通过 `default_scope` 指定兜底 scope）。
- `ScopeRule(method, path_pattern, scope)` 支持 `*` 通配与 `{name}` 单段参数；默认规则覆盖 `FlowForgeWSGIApp` 的 `/api/v1/*` 路由。`/health` 默认豁免鉴权，仍会生成 `X-Request-ID` 并写审计事件。
- 限流拒绝返回 429、`Retry-After` 与结构化错误；写请求携带 `Idempotency-Key` 时按“主体 + 键 + 方法/路径/查询/请求体指纹”去重，完成后重放缓存状态、响应头与响应体（`Idempotency-Replayed: true`），进行中或载荷不同返回 409，5xx 或下游异常会释放租约以便重试。
- 审计记录包含 request_id、状态码、耗时、主体、方法、路径与所需 scope，不记录请求头、查询串或请求体；`auth_enabled`、`rate_limit_enabled`、`idempotency_enabled`、`audit_enabled` 可独立开关。

```python
from flowforge import (
    FlowForgeMiddleware,
    IdempotencyStore,
    InMemoryApiKeyService,
    InMemoryAuditLog,
    MiddlewareConfig,
    ScopeRule,
    TokenBucketRateLimiter,
)

# api_app 可以是 FlowForgeWSGIApp，也可以是任意 WSGI callable
protected_app = FlowForgeMiddleware(
    api_app,
    auth=auth,  # InMemoryApiKeyService 或实现 verify_api_key()/authenticate() 的端口
    rate_limiter=TokenBucketRateLimiter(capacity=60, refill_rate=1.0),
    idempotency_store=IdempotencyStore(),
    audit_log=InMemoryAuditLog(),
    config=MiddlewareConfig(
        auth_exempt_paths=("/health", "/webhooks/*"),  # Webhook 使用自身 HMAC 验签
        scope_rules=(
            ScopeRule("GET", "/api/v1/workflows", "workflows:read"),
            ScopeRule("POST", "/api/v1/workflows", "workflows:write"),
            ScopeRule("GET", "/api/v1/workflows/{workflow_id}", "workflows:read"),
        ),
        max_body_bytes=1_048_576,
    ),
)
```

默认 `MiddlewareConfig` 四层全部开启，因此需要同时注入对应组件；只使用部分能力时关闭未用层即可，例如 `MiddlewareConfig(rate_limit_enabled=False, idempotency_enabled=False, audit_enabled=False)`。开启但缺少组件会立即抛出 `MiddlewareConfigurationError`，避免静默降级。包装 `FlowForgeWSGIApp` 时，底层应用应使用 `create_wsgi_app(service, api_key=None)`，由中间件统一完成 API 密钥与 scope 鉴权。

指标基数上限按单个指标族生效：达到 `max_series_per_metric` 后，已有 label 组合仍可更新，新组合会抛出 `CardinalityLimitError` 而不是被静默丢弃。动态 label 模式在首次采样时锁定 label 名称集合。

## 用量计量与配额

`flowforge.metering` 提供可注入时钟、线程安全且零第三方依赖的 API 用量计量与配额能力：

- `MeteringService` 按 `principal_id` / `api_key_id` 记录请求数、运行数与节点执行数；`record_usage()` 适合事件日志，`check_and_record()` 在同一原子操作内完成重复事件判定、配额检查与写入，避免并发透支。
- 支持 `sliding`（默认 1 小时，可配置 `window_seconds`）、UTC 自然日 `daily` 与自然月 `monthly` 窗口；自然日/月窗口包含窗口起点并截止到 `now`，滑动窗口排除恰好到期的旧事件。
- `QuotaDefinition` 可按主体或 API 密钥作用域配置；`hard_limit=True` 时超出 `limit` 会抛出 `QuotaExceededError` 且不写入事件，`soft_limit`（或关闭硬限额）命中时通过 `MeteringDecision.warnings` 返回非敏感告警。
- `usage_for_window()` 返回指定窗口聚合与边界，`report(start, end)` 输出按 UTC 天和按 `(principal_id, api_key_id)` 的汇总；`InMemoryUsageStore` 实现 `UsageStore` 协议，PostgreSQL/Redis 等外部存储可通过鸭子类型注入并自行保证 `check_and_append` 的事务原子性。

```python
from datetime import datetime, timezone

from flowforge import (
    MeteringService,
    QuotaDefinition,
    UsageMetric,
    WindowType,
)

metering = MeteringService()
metering.set_quota(
    QuotaDefinition(
        quota_id="daily-runs",
        metric=UsageMetric.RUNS,
        window=WindowType.DAILY,
        limit=100,
        soft_limit=80,
    )
)

# 原子检查并记录：超出硬配额时抛出 QuotaExceededError，不写入用量
decision = metering.check_and_record(
    principal_id="user-1",
    api_key_id="key-1",
    requests=1,
    runs=1,
    node_executions=4,
    event_id="run-2026-12-28-001",  # 同一 event_id 重放幂等
)
if decision.warnings:
    print("quota warning:", decision.warnings[0].quota_id)

report = metering.report(
    datetime(2026, 12, 1, tzinfo=timezone.utc),
    datetime(2027, 1, 1, tzinfo=timezone.utc),
    principal_id="user-1",
)
print(report.total.requests, report.by_day, report.by_key)
```

## 多租户工作区

`flowforge.tenancy` 提供零第三方依赖的多租户边界、成员角色、邀请加入、仓储隔离和每工作区配额：

- `Role` 与 `Permission` 构成显式权限矩阵：`viewer` 只读，`editor` 可创建/更新工作流并执行/取消运行，`admin` 可管理工作区和成员及删除工作流，`owner` 额外拥有删除工作区权限；服务同时保护最后一个 owner，禁止被降级或移除。
- `TenancyService` 管理工作区、成员关系、配额和单次邀请。邀请令牌使用高熵随机值，仓储仅保存 SHA-256 哈希，支持注入时钟、过期时间、撤销、指定受邀主体和并发安全的单次接受。
- `RepositoryIsolationGuard` 包装现有 `WorkflowRepository` / `RunRepository`，按工作区维护资源归属，所有读取、列表和计数仅返回当前租户资源；访问其他租户或未归属记录会抛出 `CrossTenantAccessError`，并通过兼容 `InMemoryAuditLog.append` 的审计钩子记录拒绝事件。
- `WorkspaceQuota` 限制每工作区工作流数量及 `pending`/`running` 并发运行数量；新建工作流和进入活动状态的运行在守卫锁内原子校验，超限时抛出 `WorkspaceQuotaExceededError` 并记录审计事件。
- 持久化存储可通过 `TenancyStore` 协议注入；同一组底层仓储应共享一个 `RepositoryIsolationGuard`，以确保归属索引一致。

```python
from flowforge import (
    InMemoryAuditLog,
    InMemoryRunRepository,
    InMemoryWorkflowRepository,
    RepositoryIsolationGuard,
    Role,
    TenancyService,
    WorkflowDefinition,
)

tenancy = TenancyService()
workspace = tenancy.create_workspace("alice", "Payments")
issued = tenancy.invite_member("alice", workspace.workspace_id, "bob", Role.EDITOR)
membership = tenancy.accept_invitation(issued.token, "bob")  # 仅返回一次明文令牌
tenancy.set_workspace_quota(
    "alice", workspace.workspace_id, max_workflows=50, max_concurrent_runs=5
)

audit = InMemoryAuditLog()
guard = RepositoryIsolationGuard(
    InMemoryWorkflowRepository(),
    InMemoryRunRepository(),
    audit_hook=audit,
    quota_provider=tenancy.get_workspace_quota,
)
workflows = tenancy.workflow_repository(guard, "alice", workspace.workspace_id)
workflows.save(WorkflowDefinition(id="sync-orders"))

# 另一工作区的守卫视图看不到该工作流，并会拒绝跨租户访问及写入审计事件
other = tenancy.create_workspace("carol", "Other")
other_workflows = tenancy.workflow_repository(guard, "carol", other.workspace_id)
assert other_workflows.list() == []
```

## CLI

`python -m flowforge.cli` 提供以下命令：

```bash
PYTHONPATH=src python3 -m flowforge.cli validate workflow.json --json
PYTHONPATH=src python3 -m flowforge.cli run workflow.json --input '{"name": "Ada"}' --db flowforge.db
PYTHONPATH=src python3 -m flowforge.cli export workflow.json --output bundle.json
PYTHONPATH=src python3 -m flowforge.cli import bundle.json --db flowforge.db
PYTHONPATH=src python3 -m flowforge.cli doctor --json
PYTHONPATH=src python3 -m flowforge.cli runs --db flowforge.db --json
PYTHONPATH=src python3 -m flowforge.cli runs show <run-id> --db flowforge.db --json
PYTHONPATH=src python3 -m flowforge.cli nodes
PYTHONPATH=src python3 -m flowforge.cli version --json
PYTHONPATH=src python3 -m flowforge.cli serve
```

- `validate <file.json> [--json]`：解析 JSON、校验 DAG 结构并检查内置节点 handler；输出 `valid`/`issues` 问题清单，错误时在 stderr 输出结构化问题。
- `run <file.json> [--input JSON] [--db PATH]`：执行工作流并输出完整运行 JSON；未指定 `--db` 时使用内存仓储，指定后工作流与运行记录持久化到 SQLite。
- `export <file.json|workflow-id> [--output FILE]`：导出单个工作流；也可用 `--workflow-id ID` 或 `--all` 从 `--db`/`FLOWFORGE_DB_PATH` 导出。省略 `--output` 时把 bundle JSON 写到 stdout。生成 `flowforge.portability.bundle` v1 格式（仅工作流定义，不包含密钥），文件以原子替换和 `0600` 权限写入。
- `import <bundle.json> [--db PATH] [--replace] [--dry-run]`：校验整个 bundle 后以事务导入 SQLite；相同定义会幂等跳过，冲突定义需显式 `--replace`，任何冲突都会回滚整批导入。
- `doctor [--json]`：检查 Python 版本、当前目录/临时目录/数据库目录权限、`FLOWFORGE_*` 配置及可选依赖（`psycopg`、`redis`、`sqlalchemy`）状态，输出结构化报告；不会输出 API Key 等配置值。
- `runs [list] [--workflow-id ID] [--status STATUS] [--limit N] [--offset N] [--db PATH] [--json]`：列出持久化运行记录；`runs show <run-id>` 或 `runs <run-id>` 查看单条运行详情。
- `nodes`：输出内置节点目录 JSON。
- `version [--json]`：输出版本 JSON。
- `serve`：用标准库 `wsgiref` 启动 API；读取 `FLOWFORGE_HOST`（默认 `127.0.0.1`）、`FLOWFORGE_PORT`（默认 `8000`）、`FLOWFORGE_API_KEY`（未设置则关闭鉴权）与 `FLOWFORGE_DB_PATH`（默认 `:memory:`）。启动日志不会输出 API Key。

所有命令均接受全局或子命令级 `--json` 与 `--verbose`。正常输出与错误（stderr）均为 JSON；默认不打印 traceback，仅 `--verbose` 时在错误对象中附带脱敏后的 traceback。退出码约定：`0` 成功；`1` 运行失败、导入/数据库冲突或环境检查失败；`2` 参数、输入 JSON、bundle 格式、工作流校验或配置错误；`130` 用户中断。

Portability bundle 也可在 Python API 中直接使用：

```python
from flowforge import create_bundle, bundle_from_json, bundle_to_json

bundle = create_bundle([workflow])
text = bundle_to_json(bundle)
restored = bundle_from_json(text)
print([item.id for item in restored.workflows])
```

## Docker

`Dockerfile` 基于 `python:3.12-slim`，以非 root 用户 `flowforge` 运行，并内置访问 `/health` 的 `HEALTHCHECK`。默认使用 SQLite 文件持久化：

```bash
FLOWFORGE_API_KEY=replace-me docker compose up --build
```

Compose 中 `app` 将 SQLite 保存到命名卷 `/data/flowforge.sqlite3`；设置 `FLOWFORGE_DB_PATH=:memory:` 可切换为进程内存存储。`postgres` 与 `redis` 目前仅作为占位服务，尚未接入应用，默认不启动；需要时可执行 `docker compose --profile placeholders up`。生产部署应通过环境变量或密钥管理器提供 `FLOWFORGE_API_KEY` 与 `POSTGRES_PASSWORD`。

## 备份与恢复

`flowforge.backup` 提供带清单校验的 JSON/ZIP 备份包：导出工作流、运行记录、调度、审计链头与审计事件，以及凭据元数据（仅字段名与版本信息，不包含任何明文密钥或加密值）。清单包含格式版本、导出时间、SHA-256 摘要与各部分计数；恢复前会完成版本兼容、摘要、计数、审计哈希链与模型校验，不绑定具体存储，只依赖注入的仓储/调度/审计/凭据协议。

```python
from flowforge import BackupRestoreConflictError, BackupService, ConflictPolicy

backup = BackupService(
    workflows=workflow_repo,
    runs=run_repo,
    schedules=schedule_store,
    audit=audit_log,
    credentials=credential_repo,
)
package_text = backup.export_json()          # 或 export_zip() -> bytes
summary = backup.export_summary()            # 仅元数据，可用于记录备份摘要

plan = backup.plan_restore(package_text)     # 只读预览 create/overwrite/skip
preview = backup.restore(
    package_text,
    policy=ConflictPolicy.SKIP,              # skip / overwrite / error
    dry_run=True,
)
result = backup.restore(package_text, policy=ConflictPolicy.OVERWRITE)
assert result.applied and result.created >= 0
```

- 冲突策略：`skip` 保留已有记录并跳过相同内容；`overwrite` 覆盖冲突记录但对完全一致的数据保持幂等跳过；`error` 在任何写入前抛 `BackupRestoreConflictError`。
- 审计链只接受空链全量恢复或现有链前缀一致时的续接；存在分叉时拒绝恢复，避免破坏哈希链。
- 非干跑恢复在进程内锁下执行，并在任一写入失败时通过快照补偿回滚已修改的部分；若注入的存储不支持回滚所需操作，会以结构化 `BackupError`/`BackupAtomicityError` 报告。

## v0.5 前端仪表盘与平台深化

v0.5 在不引入前端构建链和第三方运行时依赖的前提下，补齐了可观测、可治理、可恢复的自部署闭环：

- **仪表盘与网关**：`DashboardWSGIApp` / `mount_dashboard()` 提供运行监控页、工作流与运行列表、节点详情、状态筛选、搜索和自动刷新；静态 HTML/CSS/JS 全部由标准库服务，页面使用严格 CSP 与 `textContent` 渲染，可挂载在鉴权后的 REST API 之前。
- **API 防护中间件**：`FlowForgeMiddleware` 将 `InMemoryApiKeyService`、`TokenBucketRateLimiter`、`IdempotencyStore` 与 `InMemoryAuditLog` 组合到任意 WSGI 应用，按 `ScopeRule` 执行最小权限授权、幂等回放和脱敏审计。
- **队列与执行恢复**：`flowforge.queue` 统一 `QueueTask`、`ClaimedTask` 租约、重试退避和死信；`flowforge.worker` 提供带单调 fencing token 的工作者租约、任务认领绑定、心跳失联判定与优雅停机；`CheckpointedWorkflowRunner` 在运行边界保存校验和检查点，恢复时只执行未完成节点。
- **平台深化**：`portability` 导出版本化工作流包；`credentials` 管理结构化凭据与双版本轮换；`audit` 提供查询分页、哈希链报告与 JSONL 导出；`metering` 提供用量汇总和硬/软配额；`backup` 提供带完整性校验的 JSON/ZIP 备份与原子恢复。

推荐的标准装配链路如下，测试 `tests/test_v05_e2e.py` 即按此链路覆盖创建→导入→鉴权触发→队列分发→转换与凭据执行→审计/计量→仪表盘→备份恢复：

```python
from flowforge import (
    DashboardConfig,
    FlowForgeMiddleware,
    InMemoryQueue,
    QueueTask,
    create_wsgi_app,
    mount_dashboard,
)

# auth、limiter、idempotency、audit 均为可注入组件
secured_api = FlowForgeMiddleware(
    create_wsgi_app(service),
    auth=auth,
    rate_limiter=limiter,
    idempotency_store=idempotency,
    audit_log=audit_log,
)
gateway = mount_dashboard(
    secured_api,
    DashboardConfig(api_base="/api/v1", title="FlowForge Operations"),
)

# API 触发写入 service.run_queue；worker 领取后转为通用队列任务并执行
task_queue = InMemoryQueue(visibility_timeout=60, max_attempts=3)
task_queue.enqueue(
    QueueTask(task_id="run-1", payload={"workflow_id": "orders"})
)
claim = task_queue.dequeue(consumer="worker-1")
if claim is not None:
    try:
        # 在节点执行边界用 credentials.resolve_parameters(node.config) 解析
        # {{credential:name.field}}，不把明文写入运行记录或检查点
        run = service.run_workflow(claim.task.payload["workflow_id"], {})
        task_queue.ack(claim)
    except Exception as exc:
        task_queue.nack(claim, error=type(exc).__name__)
```

### 分布式工作者租约与心跳

`flowforge.worker` 提供 `LeaseManager` 协议、可注入时钟的 `InMemoryLeaseManager`、`HeartbeatMonitor` 与 `WorkerRuntime`。每个租约资源维护单调递增的 fencing token：租约过期被接管或释放后重新获取时 token 继续递增，旧持有者的续约、释放与任务认领都会收到 `FencingTokenError`，从而阻止脑裂写入。任务认领同时绑定租约 token 与队列 receipt，并在有效租约下保证同一 `task_id` 唯一认领；`WorkerRuntime.shutdown()` 会先停止接收新任务，等待在途任务完成，再释放租约并返回 `ShutdownReport`。

```python
from flowforge import (
    HeartbeatMonitor,
    InMemoryLeaseManager,
    InMemoryQueue,
    QueueTask,
    WorkerRuntime,
)

leases = InMemoryLeaseManager(default_ttl=30)
heartbeats = HeartbeatMonitor(timeout=30)
worker = WorkerRuntime("worker-1", leases, heartbeat_monitor=heartbeats)

lease = worker.acquire_lease("worker:orders", ttl=15)
lease = worker.heartbeat(lease, ttl=15)  # 续约并记录心跳序列

task_queue = InMemoryQueue(visibility_timeout=15)
task_queue.enqueue(QueueTask(task_id="run-1", payload={"workflow_id": "orders"}))
queued = task_queue.dequeue(consumer=worker.worker_id)
if queued is not None:
    bound = worker.begin_task(
        lease,
        queued.task.task_id,
        queue_receipt=queued.receipt,
    )
    try:
        # 在持有有效租约与 fencing token 期间执行任务并确认队列
        task_queue.ack(queued)
    finally:
        worker.finish_task(bound)

# 失联监控：heartbeats.lost_workers() / require_alive()
report = worker.shutdown(timeout=10)
assert report.timed_out is False
```

## 插件 SDK（v0.6）

FlowForge 在 `flowforge.plugins` 下提供面向第三方的插件开发包，完整指南见 [`docs/plugins.md`](docs/plugins.md)。SDK 覆盖清单脚手架与 lint、插件注册与入口发现、节点适配与节点目录、权限策略、生命周期管理、配置解析、依赖约束求解、健康检查、钩子总线、目录检索、版本迁移、可观测性、测试工具包、示例插件、调用守卫、清单完整性与 HMAC 签名、作者 CLI，以及可移植插件 ZIP 包的打包与解包。

```python
from flowforge.plugins import (
    GuardPolicy,
    PluginInvocationGuard,
    lint_manifest,
    pack_bundle,
    register_examples,
    scaffold_manifest,
    sign_manifest,
    unpack_bundle,
    verify_signature,
)

manifest = scaffold_manifest("text-tools", "Text statistics plugin")
assert lint_manifest(manifest).ok

key = b"0123456789abcdef"
signature = sign_manifest(manifest, key)
assert verify_signature(manifest, signature, key)

bundle = pack_bundle(manifest, {"text_tools.py": b"# plugin implementation\n"})
contents = unpack_bundle(bundle)
assert contents.manifest == manifest

guard = PluginInvocationGuard(GuardPolicy(allowed_permissions=frozenset({"network"})))
result = guard.invoke(
    register_examples()["text_stats"],
    "hello flowforge",
    permissions={"network"},
    payload="hello flowforge",
)
assert result.value == {"char_count": 15, "word_count": 2, "line_count": 1}
```

`flowforge.plugins` 默认导出全部插件子模块的公开 API，可直接从包根导入。

## 运行测试

测试仅使用标准库 `unittest`，在仓库根目录执行：

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

测试覆盖领域模型、执行引擎、内置节点、持久化、应用服务、WSGI API 与 CLI：标识符与图结构校验、序列化、拓扑排序、
兼容 type/kind 的处理器注册、上下文模板安全解析、分支合并、跳过传播、重试退避、
事件顺序、幂等键、超时检查、运行记录序列化，以及 `set_fields`/`json_transform`/
`csv_parse`/`csv_format`/`if`/`for_each`/`wait`/`http_request`/`file_read`/
`file_write`/`file_list`/`send_email`/`sub_workflow` 的成功与错误路径（路径穿越、
符号链接逃逸、大小上限、base64 往返与原子写、子流程嵌套/环/深度/失败传播与输出隔离）；
持久化测试还覆盖内存/SQLite CRUD、分页与时间/状态筛选、乐观并发冲突、SQLite
迁移与事务回滚、Outbox 生命周期/退避、原子 `save_run_with_events`；通用 DB-API
适配器测试使用 `sqlite3` 验证建表/索引、`?`/`%s` 参数适配、事务提交与回滚、
独立连接并发版本冲突及并发 Outbox claim 不重复投递；节点与安全测试还覆盖密钥不泄漏
（SSRF、注入式 transport 与 opener、非 2xx、超时、密钥脱敏等）；应用测试覆盖服务 CRUD、
校验与冲突、运行+Outbox 原子保存、WSGI 鉴权/错误格式/分页/请求体上限；调度与触发测试
覆盖 cron 解析与时区求值、misfire 策略、并发槽、Webhook HMAC 验签/重放/禁用/幂等、
手动触发入队、队列优先级/容量背压与死信，以及 CLI `validate`/`run`/`export`/`import`/`doctor`/`runs`/`version` 的退出码、JSON 输出、幂等导入、冲突回滚、环境自检与 `--verbose` 行为（测试直接调用 WSGI，不联网）。v0.4 测试还覆盖 API 密钥与 scope、审计哈希链、令牌桶限流、幂等回放、WSGI 中间件的 401/403/429/409 结构化错误与 request_id/审计脱敏、指标并发计数与 Prometheus 渲染、健康检查异常隔离及 JSON 日志脱敏。
仪表盘测试覆盖页面结构与配置渲染、标题 HTML 转义、严格 CSP 与安全响应头、本地静态资源、
404/405/HEAD 路由行为、WSGI 委托以及仪表盘与真实 REST API 的路径集成。v0.5 端到端测试
`tests/test_v05_e2e.py` 串联可移植工作流包、鉴权/限流/幂等中间件、两级队列与租约、转换节点与
凭据引用、检查点恢复、审计查询、用量配额、仪表盘挂载以及 JSON/ZIP 备份原子恢复，并覆盖
401/403/429、凭据解析失败、备份篡改与冲突策略等错误路径。
插件 SDK 测试覆盖清单、注册、权限、生命周期、配置、依赖、健康、钩子、目录、迁移、可观测性、
脚手架、测试工具包、示例、守卫、完整性、签名、作者 CLI 与插件包，并由
`tests/test_plugin_integration.py` 串联端到端流程。

## 路线图

详见 `PLAN.md`。当前状态：

- **v0.1 核心引擎**：已完成（领域模型、DAG 校验、同步 Runner、重试、跳过传播、事件与运行记录）。
- **v0.2 调度与触发**：已完成（五字段 cron 与时区/misfire、Webhook HMAC 验签与幂等、手动触发、优先级队列/背压、每调度并发控制及 REST API）。
- **v0.3 节点库**：已完成（manual/set_fields/json/csv/if/switch/for_each/wait/http_request、集合运算 filter/sort/group/dedupe、file_read/file_write/file_list、send_email、sub_workflow）。
- **v0.4 持久化与 API**：已完成（2026-12-28，版本 0.4.0：API 密钥/权限、审计哈希链、限流/幂等、可观测性，以及内存/SQLite 仓储、Outbox、SecretVault、`WorkflowService`、WSGI REST API、CLI、Docker/CI）；PostgreSQL、SQLAlchemy 与 Redis 适配仍为后续。
- **v0.5 前端仪表盘与平台深化**：已完成（2026-12-28，版本 0.5.0：零构建运行监控仪表盘及严格 CSP/WSGI 挂载、统一任务队列/租约与 Redis Streams 适配、WSGI 鉴权限流幂等审计中间件、审计查询导出、可移植工作流包、检查点恢复、凭据管理与轮换、版本/差异管理、用量计量配额、JSON/ZIP 备份与原子恢复）；拖拽流程编辑器和独立日志视图留待后续可视化迭代。
- **v0.6 插件 SDK 与生态**：已完成（2026-12-29，版本 0.6.0：完整插件 SDK、示例插件、作者 CLI、可移植插件包、调用守卫、签名与完整性校验、测试工具包，以及 [`docs/plugins.md`](docs/plugins.md) 开发指南）。

> Note: `docs/ci.yml` is the GitHub Actions workflow; copy it to `.github/workflows/ci.yml` to enable CI (the push token lacks `workflow` scope).

## 分布式执行与可靠性（v0.7）

FlowForge v0.7 将执行能力扩展为可分布式部署的可靠工作流平台：任务通过带校验和与重试预算的信封进入队列，由 Worker Runtime 并发处理；人类审批、表达式、字段映射与模板驱动业务输入；事务 Outbox 保证事件至少一次投递并支持消费端去重；查询引擎提供筛选、排序与游标分页；SLO 与业务日历/SLA 提供可量化的服务保障。

- **分布式执行**（[`docs/execution.md`](docs/execution.md)）：任务信封、规范序列化与校验和、优先级队列、Worker Runtime/处理器注册、围栏结果存储、重试与熔断、一致性路由、租约恢复、取消令牌、死信与重放。
- **审批流程**（[`docs/approvals.md`](docs/approvals.md)）：审批请求与决策、any-one/all/majority/quorum 策略、多级升级、提醒、过期处理、委托与休假、职责分离、幂等与审计事件。
- **表达式**（[`docs/expressions.md`](docs/expressions.md)）：安全表达式求值、布尔与比较运算、集合/字符串/日期函数、路径访问与模板渲染，禁止任意代码执行。
- **数据映射**（[`docs/mapping.md`](docs/mapping.md)）：JSONPath 风格来源路径、目标路径、类型转换、默认值、条件规则、必填/唯一校验与映射报告。
- **事务 Outbox**（[`docs/outbox.md`](docs/outbox.md)）：追加幂等、租约认领与围栏、指数退避、死信与重排、有序分区、消费端去重、统计与快照。
- **查询引擎**（[`docs/query.md`](docs/query.md)）：类型化字段 Schema、筛选表达式、自然/多字段排序、偏移分页与签名游标分页（篡改检测、过期与筛选指纹绑定）。
- **工作流模板**（[`docs/templates.md`](docs/templates.md)）：参数声明与校验、默认值/枚举/数值约束、模板注册表与版本管理、实例化与密钥参数脱敏。
- **SLO 指标**（[`docs/slo.md`](docs/slo.md)）：滚动窗口与分桶计数器、直方图分位数、错误预算、燃烧率、多窗口告警、预测与 Markdown/JSON 报告。
- **业务日历与 SLA**（[`docs/calendar.md`](docs/calendar.md)）：不可变业务日历、时区/DST 感知的工作时间运算、节假日/例外工作日/半日、日历代数与注册表、SLA 策略/追踪/暂停恢复、升级与违约事件及统计。

```python
from datetime import datetime, time, timedelta, timezone
from flowforge.approvals import ApprovalPolicy, ApprovalService, Verdict
from flowforge.calendar import BusinessCalendar, SlaPolicy, SlaService, TimeRange
from flowforge.expressions import evaluate
from flowforge.mapping import MappingEngine
from flowforge.templates import TemplateParameter, WorkflowTemplate, instantiate

template = WorkflowTemplate(
    template_id="orders",
    name="Orders",
    version="1.0.0",
    parameters=[TemplateParameter("region", "string")],
    definition={"region": "{{param.region}}", "approval_above": 100},
)
config = instantiate(template, {"region": "us"})
mapped, report = MappingEngine(
    [{"target_path": "amount", "source_path": "$.amount", "transform": "to_int"}]
).apply({"amount": "125"})
assert report.ok

if evaluate("amount > approval_above", {**mapped, **config}):
    approvals = ApprovalService()
    request = approvals.create(
        request_id="order-1",
        run_id="run-1",
        workflow_id="orders",
        node_id="approval",
        title="Approve order",
        requester="api",
        approver_users=("reviewer",),
        policy=ApprovalPolicy.any_one(),
        expires_at=approvals.current_time() + timedelta(hours=2),
    )
    decided = approvals.decide(request.request_id, "reviewer", Verdict.APPROVE)

calendar = BusinessCalendar(
    "support",
    "UTC",
    weekday_hours=[(TimeRange(time(9), time(17)),)] * 5 + [(), ()],
)
sla = SlaService(calendar)
sla.start_ticket(
    "order-1",
    SlaPolicy("order-sla", timedelta(hours=1), timedelta(hours=4)),
    now=datetime(2026, 1, 5, 9, tzinfo=timezone.utc),
)
sla.record_response("order-1", decided.decisions[0].decided_at)
```

## 可视化编辑器后端与生产适配（v0.8）

FlowForge v0.8（版本 0.8.0）补齐可视化编辑器的后端地基与生产部署适配，核心仍零第三方依赖。新增包：`flowforge.editor`、`flowforge.editor_api`、`flowforge.adapters`、`flowforge.runtime`、`flowforge.streaming`、`flowforge.search`、`flowforge.metrics`、`flowforge.config`、`flowforge.notifications`：

- **编辑器文档模型**（[`docs/editor.md`](docs/editor.md)）：不可变文档/节点/边/组、几何与视口变换、命令式操作与撤销历史、结构化 diff/patch、分层自动布局与正交连线路由、框选/对齐/分布、小地图、静态诊断 lint、编译为可执行工作流、原生/通用/n8n 格式互换（凭据剥离）、多人协作 presence/版本向量/三方合并。
- **编辑器 API**（[`docs/editor-api.md`](docs/editor-api.md)）：WSGI REST 接口，乐观锁、批量操作、服务端 undo/redo、布局/编译/lint、导入导出、ETag。
- **生产适配器**（[`docs/adapters.md`](docs/adapters.md)）：PostgreSQL（连接池、版本化迁移、仓储、乐观锁、读写分离、慢查询指纹）与 Redis（分布式锁、缓存防击穿、Pub/Sub、限流、幂等键），均以协议注入、无硬依赖。
- **执行运行时**（[`docs/runtime.md`](docs/runtime.md)）：幂等提交、优先级调度、租约、心跳与过期回收、取消、重试退避、拓扑执行与分支失败策略、快照崩溃恢复。
- **事件流**（[`docs/streaming.md`](docs/streaming.md)）：事件 Hub（回放不重不漏、慢消费者背压策略）、SSE 编解码（分块/UTF-8 安全）、WSGI 流式响应与 Last-Event-ID 续传。
- **全文检索**（[`docs/search.md`](docs/search.md)）：中英文分词、查询语法（短语/通配/字段限定）、BM25、字段加权、安全高亮、增量索引。
- **指标与健康**（[`docs/metrics.md`](docs/metrics.md)）：Prometheus 兼容 Counter/Gauge/Histogram/Summary、文本 exposition 渲染与解析、健康检查聚合。
- **配置与部署**（[`docs/deployment.md`](docs/deployment.md)）：环境变量/dotenv 配置、dev/test/prod 预设、生产安全检查、Docker Compose 含 PostgreSQL/Redis 健康检查。
- **通知**（[`docs/notifications.md`](docs/notifications.md)）：Webhook（HMAC 签名）/Email/Slack 渠道、偏好路由、静默时段、模板渲染、失败降级与去重。
- **CLI**（[`docs/cli.md`](docs/cli.md)）：`editor validate/compile/layout/export/import/stats` 子命令。

## 平台深化与多租户（v0.9）

FlowForge v0.9（版本 0.9.0）面向多租户生产使用补齐平台层能力，核心仍零第三方依赖。新增包：`flowforge.rbac`、`flowforge.identity`、`flowforge.webhooks`、`flowforge.storage`、`flowforge.privacy`、`flowforge.feature_flags`、`flowforge.openapi`、`flowforge.environments`、`flowforge.forms`：

- **RBAC**（[`docs/rbac.md`](docs/rbac.md)）：`resource:action` 权限与通配符、角色继承与环检测、deny 优先、租户/所有者条件、决策解释轨迹、默认角色种子、状态导出导入。
- **Identity**（[`docs/identity.md`](docs/identity.md)）：PBKDF2 密码哈希与历史、强度评分、登录锁定、会话滑动/绝对过期与并发上限、邀请令牌（仅存哈希）、TOTP MFA 与恢复码。
- **Webhooks**（[`docs/webhooks.md`](docs/webhooks.md)）：出站事件扇出、HMAC 签名与密钥轮换、指数退避重试与 Retry-After、熔断器、死信、SSRF 防护。
- **Storage**（[`docs/storage.md`](docs/storage.md)）：租户隔离键、内存/本地磁盘原子后端、分片上传、租户配额、预签名 URL、生命周期规则、分页列表。
- **Privacy**（[`docs/privacy.md`](docs/privacy.md)）：PII 检测（Luhn/IBAN/身份证校验等）与脱敏策略、保留策略与法律保全、主体数据导出/擦除证书、同意管理。
- **Feature Flags**（[`docs/feature-flags.md`](docs/feature-flags.md)）：定向规则（多运算符/语义版本）、确定性灰度分桶、评估原因与统计、快照与状态导入导出。
- **OpenAPI**（[`docs/openapi.md`](docs/openapi.md)）：OpenAPI 3.1 文档构建、JSON Schema 子集校验、文档结构校验、WSGI `/openapi.json` 与自包含文档页（ETag/CSP）。
- **Environments**（[`docs/environments.md`](docs/environments.md)）：环境变量继承链与差异、工作流快照哈希、发布晋升（四眼审批/层级顺序/必填变量）、回滚、漂移检测。
- **Forms**（[`docs/forms.md`](docs/forms.md)）：人任务表单模式、条件可见与计算字段、提交校验与错误收集、无障碍 HTML 渲染、任务生命周期与 SLA/升级/委派。

## 可观测与商业化（v0.10）

FlowForge v0.10（版本 0.10.0）补齐生产可观测性与商业化基础能力，核心仍零第三方依赖。新增包：`flowforge.tracing`、`flowforge.alerts`、`flowforge.billing`：

- **Tracing**（[`docs/tracing.md`](docs/tracing.md)）：Span 生命周期与工作流追踪、W3C traceparent/tracestate 与 baggage 上下文传播、采样策略、同步/批量处理器及内存与 JSON Lines 导出器。
- **Alerts**（[`docs/alerts.md`](docs/alerts.md)）：告警模型与指纹去重、确认/解决/过期生命周期、标签匹配与路由、静默与抑制、分组调度，以及通知去重、重试退避与分发。
- **Billing**（[`docs/billing.md`](docs/billing.md)）：多币种 Money 运算、阶梯定价与用量计费、折扣/优惠券/税费、发票与支付状态流转、FIFO 额度账本及订阅试用与按比例计费。
