# FlowForge 插件开发指南

本文面向 FlowForge 插件作者，说明如何编写插件清单、注册节点、声明权限、接入生命周期与健康监控、校验发布包完整性，以及如何使用测试工具包在本地验证插件。

## 1. 插件目录结构

一个最小插件包建议包含以下文件：

```text
my-plugin/
├── plugin.json          # 插件清单（默认使用 manifest 模块的发现规则）
├── my_plugin.py         # 插件入口，暴露 module:attr 形式的 entrypoint
└── tests/
    └── test_my_plugin.py
```

插件作者工具位于 `flowforge.plugins.authoring`，可用于校验清单和生成合规清单：

```python
from flowforge.plugins.authoring import (
    format_lint_report,
    lint_manifest,
    scaffold_manifest,
)

manifest = scaffold_manifest("csv-cleaner", "Clean empty rows from CSV data")
report = lint_manifest(manifest)
print(format_lint_report(report))
assert report.ok
```

## 2. 清单格式

FlowForge 使用 `flowforge.plugins.manifest.PluginManifest` 解析和验证清单。核心字段如下：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `name` | 是 | 插件唯一名称，必须为小写连字符格式，例如 `csv-cleaner`；模式来自 `PLUGIN_NAME_PATTERN`。 |
| `version` | 是 | 语义化版本（SemVer），例如 `1.2.0` 或 `1.2.0-beta.1`；模式来自 `SEMVER_PATTERN`。 |
| `description` | 是 | 面向用户的插件说明，建议长度为 3 到 280 个字符。 |
| `entrypoint` | 推荐 | 入口点，格式为 `module:attr`，例如 `my_plugin:plugin`；模式来自 `ENTRY_POINT_PATTERN`。 |
| `permissions` | 否 | 插件所需权限字符串列表，默认应为空列表。 |
| `author` | 否 | 作者或维护团队信息。 |
| `api_version` | 兼容字段 | SDK/API 版本，格式为 `MAJOR.MINOR`。 |
| `min_flowforge_version` | 否 | 宿主最低版本要求。 |
| `dependencies` | 否 | 依赖插件及版本约束，由 `flowforge.plugins.dependencies` 处理。 |

清单示例：

```json
{
  "name": "csv-cleaner",
  "version": "0.1.0",
  "description": "Clean empty rows and normalize headers in CSV data",
  "entrypoint": "csv_cleaner:plugin",
  "permissions": [],
  "author": "Example Team",
  "api_version": "1.0",
  "min_flowforge_version": "0.5.0"
}
```

清单校验应优先使用 `LintReport`，它区分阻塞性的 `errors` 与非阻塞性的 `warnings`。`name`、`version`、`description` 缺失时会产出错误；未知权限会产出 warning，便于在多版本宿主间保持前向兼容。`report.ok` 仅在没有任何 error 时为 `True`。

## 3. 注册插件与节点

插件通过 `flowforge.plugins.registry.PluginRegistry` 注册，并由 `flowforge.plugins.loader.discover_plugin_manifests` 发现清单。插件暴露的节点可通过 `flowforge.plugins.adapter` 适配并接入宿主节点目录：

```python
from flowforge.plugins.adapter import (
    PluginNodeSpec,
    adapt_plugin_nodes,
    register_plugin_nodes,
)
from flowforge.plugins.registry import PluginRegistry


def create_node_specs() -> list[PluginNodeSpec]:
    return [
        PluginNodeSpec(
            kind="action/csv_clean",
            title="Clean CSV",
            description="Remove empty rows from CSV text",
        )
    ]


registry = PluginRegistry()
specs = adapt_plugin_nodes(create_node_specs())
register_plugin_nodes(registry, specs)
```

注册前应确保：

- 插件 `name` 全局唯一，避免触发 `PluginConflictError`。
- 节点 `kind` 不与内置节点或其他插件冲突，否则会触发 `PluginNodeConflictError`。
- `entrypoint` 能被当前 Python 环境导入，且目标属性存在。
- 依赖插件满足 `flowforge.plugins.dependencies` 的版本约束。

## 4. 权限模型

权限由 `flowforge.plugins.permissions` 统一评估。当前内置权限由 `KNOWN_CAPABILITIES` 定义，包含：

- `network`：访问外部网络。
- `filesystem`：读写插件允许访问的文件系统路径。
- `credentials`：读取宿主提供的凭据或密钥。
- `subprocess`：启动子进程。
- `scheduler`：注册或管理调度任务。

权限风险评估使用 `CAPABILITY_RISKS`、`CapabilityRiskLevel` 与 `PermissionPolicy`。宿主通过 `evaluate_manifest` 对清单进行评估；未授权或高风险权限会被拒绝并抛出 `PluginPermissionDenied`。

```python
from flowforge.plugins.permissions import (
    PermissionPolicy,
    evaluate_manifest,
)
from flowforge.plugins import PluginManifest

manifest = PluginManifest.from_dict(
    {
        "name": "csv-cleaner",
        "version": "0.1.0",
        "description": "Clean CSV data",
        "entrypoint": "csv_cleaner:plugin",
        "permissions": ["filesystem"],
    }
)
policy = PermissionPolicy()
report = evaluate_manifest(manifest, policy)
```

插件只应声明实际需要的权限。权限最小化既便于用户审计，也能降低安装和运行时审批成本；不要为了未来可能的功能预先申请高风险权限。

## 5. 生命周期

插件生命周期由 `flowforge.plugins.lifecycle.PluginLifecycleManager` 管理。`PluginLifecycleState` 描述加载、初始化、启动、停止、卸载等状态，状态转换受 `VALID_TRANSITIONS` 保护；非法转换会触发 `PluginTransitionError`。

```python
from flowforge.plugins.lifecycle import (
    PluginLifecycleManager,
    PluginValidator,
)

manager = PluginLifecycleManager()
validator = PluginValidator()

# 插件应实现幂等的启动、停止和清理逻辑。
# 宿主在状态转换前调用 validator，并在失败时回滚到安全状态。
```

插件实现约定：

- 初始化阶段仅准备轻量资源，不在导入时执行网络或磁盘副作用。
- 启动与停止必须可重复调用，并正确处理部分初始化失败。
- 释放文件句柄、连接、线程和子进程，避免宿主卸载后残留资源。
- 生命周期钩子中抛出异常时，宿主会记录 `PluginLifecycleError` 并阻止不安全的后续转换。

## 6. 健康检查与熔断

健康监控由 `flowforge.plugins.health.PluginHealthMonitor` 提供。监控器汇总 `HealthCheckResult`、`HealthCheckReport` 与 `HealthSummary`，并通过 `CircuitState` 管理熔断状态。

典型状态流转如下：

1. `CLOSED`：插件健康，正常处理请求。
2. `OPEN`：连续失败达到阈值，熔断器打开，请求快速失败。
3. `HALF_OPEN`：经过冷却时间后允许少量探测请求，成功则回到 `CLOSED`，失败则重新打开。

插件应在健康检查中返回明确结果，不要执行昂贵操作：

```python
from flowforge.plugins.health import (
    HealthCheckResult,
    HealthStatus,
    PluginHealthMonitor,
)

monitor = PluginHealthMonitor()

def check_plugin() -> HealthCheckResult:
    return HealthCheckResult(
        name="csv-cleaner",
        status=HealthStatus.HEALTHY,
        message="ready",
    )
```

当熔断器处于 `OPEN` 状态时，宿主不会继续调用插件节点。插件应在日志中区分自身故障、依赖故障和临时网络故障，避免将短暂抖动误判为永久不可用。

## 7. 完整性与签名

插件发布包应提供 SHA-256 校验值，宿主使用 `flowforge.plugins.catalog.verify_checksum` 校验文件内容。校验不匹配时抛出 `PluginChecksumMismatchError`。

```python
from flowforge.plugins.catalog import (
    PluginChecksumMismatchError,
    SHA256_HEX_PATTERN,
    verify_checksum,
)

expected = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
verify_checksum(b"", expected)  # 校验字节内容与 SHA-256 十六进制摘要
```

发布流程建议：

- 对确定的构建产物计算 SHA-256，而不是对临时目录或可变文件计算。
- 将摘要写入发布元数据，并确保摘要与版本号、文件名绑定。
- 使用离线或受控密钥对摘要和发布元数据签名；签名私钥不得进入仓库。
- 宿主或安装器在解压前验证摘要与签名，验证失败时拒绝安装。
- 保留旧版本签名与校验记录，支持审计和回滚调查。

## 8. 完整示例插件

下面示例实现一个简单的 CSV 清理插件。示例仅用于说明结构，实际业务逻辑应按需增加输入校验和错误处理。

```python
"""csv_cleaner.py - minimal FlowForge plugin example."""

from __future__ import annotations

from flowforge.plugins.adapter import PluginNodeSpec


def clean_csv(text: str) -> str:
    """Remove blank lines and normalize line endings."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)


class CsvCleanerPlugin:
    """Entrypoint object returned by the plugin module."""

    name = "csv-cleaner"
    version = "0.1.0"


plugin = CsvCleanerPlugin()


def node_specs() -> list[PluginNodeSpec]:
    return [
        PluginNodeSpec(
            kind="action/csv_clean",
            title="Clean CSV",
            description="Remove empty rows from CSV text",
        )
    ]
```

对应清单可使用作者工具生成后再补充元数据：

```python
from flowforge.plugins.authoring import lint_manifest, scaffold_manifest

manifest = scaffold_manifest(
    "csv-cleaner",
    "Clean empty rows and normalize line endings in CSV data",
)
manifest.update(
    {
        "author": "Example Team",
        "api_version": "1.0",
        "min_flowforge_version": "0.5.0",
    }
)
assert lint_manifest(manifest).ok
```

## 9. 测试工具包

`flowforge.plugins.testing` 提供隔离的测试工具，无需启动完整宿主即可验证插件节点：

```python
from flowforge.plugins.testing import (
    FakePluginContext,
    PluginTestHarness,
    assert_node_output,
    assert_node_raises,
    make_manifest,
    record_calls,
)


def test_clean_csv_output() -> None:
    context = FakePluginContext()
    harness = PluginTestHarness(context=context)
    output = clean_csv("a,b\n\n1,2\n")
    assert_node_output(output, "a,b\n1,2")


def test_clean_csv_rejects_bad_input() -> None:
    with assert_node_raises(ValueError):
        clean_csv(None)  # type: ignore[arg-type]
```

测试建议：

- 使用 `make_manifest` 或 `scaffold_manifest` 构造测试清单，并用 `lint_manifest` 验证。
- 使用 `FakePluginContext` 隔离文件、网络或凭据访问；需要断言副作用时使用 `record_calls`。
- 针对节点正常输出使用 `assert_node_output`，针对预期异常使用 `assert_node_raises`。
- 覆盖空输入、非法输入、超时、权限拒绝和熔断状态等边界路径。

## 10. 发布检查清单

发布插件前逐项确认：

- [ ] `lint_manifest` 返回 `report.ok == True`，没有必须修复的 error。
- [ ] `name` 使用小写连字符格式，`version` 严格符合 SemVer。
- [ ] `entrypoint` 可导入，目标属性存在，导入过程无副作用。
- [ ] 权限列表最小化，仅包含 `KNOWN_CAPABILITIES` 中的已知权限。
- [ ] 生命周期启动、停止、清理均可重复调用，不泄漏资源。
- [ ] 健康检查有明确超时和结果，熔断阈值与恢复策略已配置。
- [ ] 构建产物已计算 SHA-256，并通过 `verify_checksum` 校验。
- [ ] 发布元数据和产物已签名，签名验证失败时安装器会拒绝安装。
- [ ] `tests/test_plugin_authoring.py` 及插件自身测试全部通过。
- [ ] README、变更日志、示例清单和发布说明已更新。
