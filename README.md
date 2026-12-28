# FlowForge

FlowForge 是一个开源、可自部署的工作流自动化平台，面向开发者与小团队。它把定时任务、Webhook、数据同步、通知、审批和报表等重复工作编排为可视化与代码双模式的 DAG 工作流。

当前仓库包含 **v0.1 核心引擎**、**v0.2 调度与触发**、**v0.3 内置节点库**与 **v0.4 持久化/API/安全闭环**：不可变领域模型、JSON 序列化、结构校验、DAG 环检测、确定性拓扑排序、同步执行引擎、五字段 cron 调度与 misfire 策略、HMAC-SHA256 Webhook 验签、优先级运行队列与并发/背压控制、按节点 `config.kind` 分发的内置节点、零第三方依赖的内存/SQLite 仓储、事务 Outbox、密钥保险库、API 密钥与 scope 权限、审计哈希链、令牌桶限流与幂等存储、指标/健康检查/结构化日志、`WorkflowService` 应用服务、标准库 WSGI REST JSON API 与 CLI。节点 HTTP 客户端使用标准库 `urllib`，WSGI 服务使用标准库 `wsgiref`，SQLite 适配器使用标准库 `sqlite3`，时区解析使用标准库 `zoneinfo`；核心、应用服务与 HTTP 适配均不依赖 FastAPI、SQLAlchemy 或 Redis。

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
│   ├── models.py            # OutboxEvent 与 JSON 冻结/时间工具
│   ├── vault.py             # 环境变量/内存 SecretVault 与 secret:// 解析
│   └── errors.py            # 版本冲突、重复记录、密钥错误（不含密钥值）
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
│   └── errors.py            # 审计校验与链完整性错误
├── apiprotection/
│   ├── __init__.py          # API 防护公共 API 导出
│   ├── rate_limit.py        # 按 key/principal 隔离的令牌桶限流器
│   ├── idempotency.py       # 带 lease 与 TTL 的幂等键状态机
│   ├── models.py            # 限流/幂等结果与请求指纹
│   ├── _validation.py       # 内部输入校验辅助
│   └── errors.py            # 限流/幂等结构化错误
├── observability/
│   ├── __init__.py          # 可观测性公共 API 导出
│   ├── metrics.py           # Counter/Gauge/Histogram、基数上限与 Prometheus 渲染
│   ├── health.py            # 健康检查注册表、汇总状态与异常隔离
│   ├── structured_logging.py# 单行 JSON 日志与递归敏感字段脱敏
│   └── errors.py            # 指标与健康检查结构化错误
├── app/
│   ├── __init__.py          # 应用层公共 API 导出
│   ├── errors.py            # NotFound/Conflict/Validation 应用错误与 HTTP 状态码
│   ├── service.py           # WorkflowService、Page 与运行/调度/触发/Outbox 编排
│   └── wsgi.py              # 标准库 WSGI REST JSON API、鉴权、Webhook 与请求限制
└── cli.py                   # python -m flowforge.cli：validate/run/nodes/serve
```

设计约束：

- **零运行时依赖**：`pyproject.toml` 中 `dependencies = []`，核心领域逻辑可独立测试。
- **可选基础设施**：FastAPI、SQLAlchemy、Redis 仅通过 `api`、`db`、`redis` extras 声明；核心不导入这些依赖，FastAPI 可挂载 WSGI 应用，SQLAlchemy/Redis 适配后续按需引入。
- **不可变模型**：模型使用冻结数据类，节点与边集合为元组，节点配置递归冻结为只读映射/元组。
- **结构化错误**：校验、环检测、节点查询和反序列化错误均携带 `code`、`message`、`details` 及专用属性。
- **确定性图算法**：Kahn 拓扑排序使用最小堆稳定选择就绪节点；检测到环时通过 DFS 返回闭合环路径，例如 `a -> b -> c -> a`。
- **兼容的 kind 分发**：`HandlerRegistry.register(NodeType, handler)` 保持原有行为；`register_kind(NodeType, kind, handler)` 可按 `config.kind` 注册多个节点。Runner 通过 `get_for_node()` 预检并在执行时分发，旧代码无需修改。
- **安全默认**：路径与模板解析均不使用 `eval`；`http_request` 默认拒绝私网/本地地址和 URL 内嵌凭据，错误中的查询参数与敏感头会被脱敏；文件节点仅允许访问宿主注入的 `file_root` 内路径。
- **六边形持久化**：`WorkflowRepository`、`RunRepository`、`OutboxStore` 与 `SecretVault` 均为 `typing.Protocol` 端口；内存实现使用锁与深拷贝隔离，SQLite 实现使用参数化查询、`schema_migrations` 版本表、事务和乐观并发 `expected_version` 校验。
- **应用边界**：`WorkflowService` 通过依赖注入组合仓储、Runner、`HandlerRegistry`、`Scheduler`、`RunQueue` 与 `WebhookReceiver`，负责工作流校验、CRUD、同步运行、调度与触发入队以及 `WorkflowRun` 与 Outbox 事件的原子保存。
- **零依赖 HTTP**：`create_wsgi_app()` 提供标准库 WSGI JSON API；鉴权使用 `hmac.compare_digest`，健康检查与 Webhook 接收公开（Webhook 使用 HMAC 验签），错误统一为结构化 JSON。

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

节点配置中的 `secret://name` 引用通过 `SecretVault` 解析。`EnvSecretVault` 默认按引用名读取环境变量，也可传入 `prefix="FLOWFORGE_SECRET_"`；`InMemorySecretVault` 仅用于测试。密钥值不会出现在异常、`repr` 或错误详情中：

```python
vault = EnvSecretVault()  # 读取环境变量 API_TOKEN
config = resolve_config_secrets(
    {"headers": {"Authorization": "Bearer secret://API_TOKEN"}},
    vault,
)
# 仅完整字符串 "secret://name" 会被解析；嵌入文本中的引用保持原样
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

v0.4 新增四个仅依赖标准库、可独立注入的模块。它们目前作为库组件提供，**尚未接入现有 WSGI 路由**，应用层可按需组合使用：

- `flowforge.auth`：不可变 `Principal`、带 scope 校验的 API 密钥创建/校验；密钥明文只返回一次，存储仅保留加盐 PBKDF2 摘要。
- `flowforge.audit`：线程安全的内存审计日志，事件通过 SHA-256 `previous_hash` 串联，`verify_chain()` 校验顺序、链接与内容哈希。
- `flowforge.apiprotection`：`TokenBucketRateLimiter` 按任意 key（如 principal ID）独立限流；`IdempotencyStore` 以 `(scope, key)` 保存处理中/已完成状态，支持 lease、TTL、响应深拷贝回放与冲突检测。
- `flowforge.observability`：`MetricsRegistry` 提供 Counter/Gauge/Histogram、label 校验、每指标基线上限与 Prometheus 文本渲染；`HealthCheckRegistry` 汇总 `healthy`/`degraded`/`unhealthy` 并隔离单个检查异常；`JsonLogFormatter` 输出单行 JSON 并递归将 `password`/`token`/`secret`/`authorization` 等敏感键替换为 `***`。

根包同时导出上述主要 API。由于 `auth` 与 `apiprotection` 都定义但含义不同的 `MAX_SCOPE_LENGTH`，根包分别以 `AUTH_MAX_SCOPE_LENGTH` 和 `APIPROTECTION_MAX_SCOPE_LENGTH` 提供别名，避免覆盖。

```python
from flowforge import (
    ApiKeyHasher,
    AuditOutcome,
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

指标基数上限按单个指标族生效：达到 `max_series_per_metric` 后，已有 label 组合仍可更新，新组合会抛出 `CardinalityLimitError` 而不是被静默丢弃。动态 label 模式在首次采样时锁定 label 名称集合。

## CLI

`python -m flowforge.cli` 提供以下命令：

```bash
PYTHONPATH=src python3 -m flowforge.cli validate workflow.json
PYTHONPATH=src python3 -m flowforge.cli run workflow.json --input '{"name": "Ada"}'
PYTHONPATH=src python3 -m flowforge.cli nodes
PYTHONPATH=src python3 -m flowforge.cli serve
```

- `validate <file.json>`：解析 JSON、校验 DAG 结构并检查内置节点 handler；成功输出摘要。
- `run <file.json> [--input JSON]`：使用内置节点与内存仓储执行工作流，输出完整运行 JSON。
- `nodes`：输出内置节点目录 JSON。
- `serve`：用标准库 `wsgiref` 启动 API；读取 `FLOWFORGE_HOST`（默认 `127.0.0.1`）、`FLOWFORGE_PORT`（默认 `8000`）、`FLOWFORGE_API_KEY`（未设置则关闭鉴权）与 `FLOWFORGE_DB_PATH`（默认 `:memory:`）。启动日志不会输出 API Key。

退出码约定：`0` 成功；`1` 运行失败或服务运行错误；`2` 参数、输入 JSON、工作流校验或配置错误；`130` 用户中断。

## Docker

`Dockerfile` 基于 `python:3.12-slim`，以非 root 用户 `flowforge` 运行，并内置访问 `/health` 的 `HEALTHCHECK`。默认使用 SQLite 文件持久化：

```bash
FLOWFORGE_API_KEY=replace-me docker compose up --build
```

Compose 中 `app` 将 SQLite 保存到命名卷 `/data/flowforge.sqlite3`；设置 `FLOWFORGE_DB_PATH=:memory:` 可切换为进程内存存储。`postgres` 与 `redis` 目前仅作为占位服务，尚未接入应用，默认不启动；需要时可执行 `docker compose --profile placeholders up`。生产部署应通过环境变量或密钥管理器提供 `FLOWFORGE_API_KEY` 与 `POSTGRES_PASSWORD`。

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
迁移与事务回滚、Outbox 生命周期/退避、原子 `save_run_with_events` 与密钥不泄漏
（SSRF、注入式 transport 与 opener、非 2xx、超时、密钥脱敏等）；应用测试覆盖服务 CRUD、
校验与冲突、运行+Outbox 原子保存、WSGI 鉴权/错误格式/分页/请求体上限；调度与触发测试
覆盖 cron 解析与时区求值、misfire 策略、并发槽、Webhook HMAC 验签/重放/禁用/幂等、
手动触发入队、队列优先级/容量背压与死信，以及 CLI `validate`/`run`/`nodes` 退出码
（测试直接调用 WSGI，不联网）。v0.4 测试还覆盖 API 密钥与 scope、审计哈希链、令牌桶限流、幂等回放、指标并发计数与 Prometheus 渲染、健康检查异常隔离及 JSON 日志脱敏。

## 路线图

详见 `PLAN.md`。当前状态：

- **v0.1 核心引擎**：已完成（领域模型、DAG 校验、同步 Runner、重试、跳过传播、事件与运行记录）。
- **v0.2 调度与触发**：已完成（五字段 cron 与时区/misfire、Webhook HMAC 验签与幂等、手动触发、优先级队列/背压、每调度并发控制及 REST API）。
- **v0.3 节点库**：已完成（manual/set_fields/json/csv/if/switch/for_each/wait/http_request、集合运算 filter/sort/group/dedupe、file_read/file_write/file_list、send_email、sub_workflow）。
- **v0.4 持久化与 API**：已完成（2026-12-28，版本 0.4.0：API 密钥/权限、审计哈希链、限流/幂等、可观测性，以及内存/SQLite 仓储、Outbox、SecretVault、`WorkflowService`、WSGI REST API、CLI、Docker/CI）；PostgreSQL、SQLAlchemy 与 Redis 适配仍为后续。
- **v0.5 前端**：未开始（流程编辑器、运行监控、日志查看）。
- **v0.6 插件 SDK 与生态**：未开始（第三方节点 SDK、示例插件、文档站）。

> Note: `docs/ci.yml` is the GitHub Actions workflow; copy it to `.github/workflows/ci.yml` to enable CI (the push token lacks `workflow` scope).
