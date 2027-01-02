# FlowForge — 开源工作流自动化平台

定位：类 n8n 的自部署工作流平台，面向开发者与小团队，把重复工作（定时任务、Webhook、数据同步、通知、审批、报表）做成可视化/代码双模式流程。
设计原则（高级工程师视角）：六边形架构、领域驱动、事件驱动、幂等与可重试、outbox 模式、可观测性优先、插件 SDK、向后兼容 API、安全默认（密钥加密存储、最小权限）。

技术栈：Python 3.12 + FastAPI + SQLAlchemy 2 + PostgreSQL + Redis（队列/调度）+ React/TypeScript 前端 + Docker Compose 部署；核心引擎纯 Python 可独立测试。

路线图：
- v0.1 核心引擎：DAG 定义/校验/拓扑执行、节点上下文、重试退避、运行记录
- v0.2 调度与触发：cron 调度、Webhook 触发、手动触发、并发控制
- v0.3 节点库：HTTP、文件、CSV/JSON 转换、邮件、条件分支（if/switch）、循环、子流程、集合运算（filter/sort/group/dedupe）——已完成（2026-12-27，版本 0.3.0）
- v0.4 持久化与 API：API 密钥/权限、审计哈希链、限流/幂等、可观测性、内存/SQLite 仓储、REST API 与密钥保险库——已完成（2026-12-28，版本 0.4.0）；PostgreSQL/SQLAlchemy/Redis 适配仍为后续
- v0.5 前端仪表盘与平台深化：已完成（2026-12-28，版本 0.5.0）；交付零构建运行监控仪表盘（工作流/运行/节点详情、筛选搜索、自动刷新、严格 CSP 与 WSGI 挂载），以及统一任务队列/租约与 Redis Streams 协议适配、WSGI 鉴权限流幂等审计中间件、审计查询导出、可移植工作流包、检查点恢复、凭据管理与轮换、工作流版本/差异、用量计量配额、JSON/ZIP 备份与原子恢复；拖拽流程编辑器与独立日志视图留待后续可视化迭代
- v0.6 插件 SDK 与生态：已完成（2026-12-29，版本 0.6.0）；交付插件清单/注册/加载/适配与节点目录、权限与生命周期、配置/依赖/健康/钩子/目录/迁移/可观测性、脚手架与测试工具包、示例插件、调用守卫、完整性与 HMAC 签名、作者 CLI、可移植插件包（ZIP 打包/解包）及开发指南 `docs/plugins.md`
- v0.7 分布式执行与可靠性：已完成（2026-12-30，版本 0.7.0）；交付分布式执行与可靠性原语、审批流程、表达式、数据映射、事务 Outbox 调度与去重、游标查询引擎、工作流模板、SLO 预算/燃烧率告警、业务日历与 SLA 追踪，以及对应包文档（`docs/execution.md`、`docs/approvals.md`、`docs/expressions.md`、`docs/mapping.md`、`docs/outbox.md`、`docs/query.md`、`docs/templates.md`、`docs/slo.md`、`docs/calendar.md`）
- v0.8 可视化编辑器后端与生产适配：已完成（2026-12-31，版本 0.8.0）；交付 editor 文档/操作/历史/patch/布局/路由/诊断/编译/互换/协作、editor_api WSGI 接口、PostgreSQL/Redis 适配、runtime 执行运行时、streaming 事件流与 SSE、search 全文检索、metrics 指标与健康、config 配置与部署、notifications 通知渠道、editor CLI 子命令、性质测试与性能基准，以及对应包文档
- v0.9 平台深化与多租户：已完成（2027-01-01，版本 0.9.0）；交付 rbac（角色权限/策略解释）、identity（会话/邀请/MFA/密码策略）、webhooks（出站投递/签名/熔断）、storage（对象存储/分片/配额/预签名）、privacy（PII 检测脱敏/保留/主体导出擦除/同意）、feature_flags（定向规则/灰度分桶）、openapi（3.1 构建/校验/WSGI 文档）、environments（环境变量继承/发布晋升/漂移检测）、forms（人任务表单/校验/渲染/SLA），以及对应包文档
- v0.10 可观测与商业化：已完成（2027-01-02，版本 0.10.0）；交付 tracing（分布式追踪/上下文传播/采样/导出）、alerts（告警生命周期/去重/路由/静默/抑制/分组/通知）、billing（定价/计费/税费/发票/额度/订阅），以及对应包文档
- v1.0 展望：前端拖拽编辑器 UI、真实 PostgreSQL/Redis 联调、llm 包、性能优化
- 持续：性能、审计日志、多租户

每日迭代：5 账号依次用 Codex 写不同模块，测试通过后提交 GitHub（davidwu646/flowforge 或 flowforge-platform），commit message 说明当日迭代。
