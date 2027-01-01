# Storage（对象/文件存储）

`flowforge.storage` 为工作流产物提供零第三方依赖的对象存储抽象：租户隔离的键、内存/本地磁盘后端、分片上传、租户配额、预签名 URL 与生命周期规则。

## 键约定

对象键按租户前缀组织：`tenants/<tenant>/<path>`。`StorageKey` 校验会拒绝 `..`、绝对路径、反斜杠、空段与控制字符；通过 `StorageService` 操作时传入租户名与相对键即可，服务负责拼装与隔离校验，跨租户访问抛 `CrossTenantOperationError`。

## 基本用法

```python
from flowforge.storage import InMemoryBackend, StorageService, TenantQuota

service = StorageService(InMemoryBackend(), presign_secret=b"change-me")
service.set_quota("acme", TenantQuota(max_bytes=10_000_000, max_objects=1000))

meta = service.put("acme", "reports/2027-01.csv", b"a,b\n1,2\n")
data = service.get("acme", "reports/2027-01.csv")
page = service.list("acme", prefix="reports/", delimiter="/")
usage = service.usage("acme")
```

- `put` 支持客户端提供 SHA-256 校验（不一致抛 `ChecksumMismatchError`）、自定义元数据与内容类型推断（按扩展名，可覆盖）。
- `head` / `exists` / `delete` / `copy` / `move` 均为租户内操作。
- `list` 支持前缀、分隔符分组（common prefixes）与不透明 continuation token 分页。

## 后端

- `InMemoryBackend`：线程安全，读时拷贝隔离，适合测试与单机小规模使用。
- `LocalDiskBackend(root)`：根目录下原子写（临时文件 + `os.replace`），路径穿越防御（解析后必须位于根内），可选 fsync。
- 自定义后端实现 `StorageBackend` 协议（put/get/delete/exists/list/head）即可接入 S3 等外部存储。

## 分片上传

`MultipartManager` 管理大文件分片：`initiate` 校验总大小与分片大小边界，`upload_part` 校验分片序号、大小规则（除最后一片外须等于 part_size）与 SHA-256，`complete` 按序组装并校验总大小/整体哈希后清理分片，另有 `abort`、列分片与过期会话清扫。

## 配额

`TenantQuota(max_bytes, max_objects)` 按租户限制总字节与对象数，`put` 前检查（超限抛 `QuotaExceededError`），`usage(tenant)` 返回已用与剩余量。覆盖写同一键按新旧大小差额计。

## 预签名 URL

`presign(tenant, key, method="GET", ttl_seconds=...)` 以 HMAC-SHA256 对方法+键+过期时间签名；`verify_presigned(...)` 常量时间校验并检查过期与方法匹配。构造 `StorageService` 时需注入 `presign_secret`，否则预签名相关调用抛 `PresignError`。

## 生命周期

`LifecycleRule` 按前缀与年龄定义动作（过期删除、转 ARCHIVE 存储类标记）；`add_lifecycle_rule(tenant, rule)` 注册，`run_lifecycle(now)` 评估并返回每条实际执行的 `LifecycleResult`。

## 状态导出

`export_state()` / `import_state(payload)` 以 JSON 形式导出/恢复元数据与配额/生命周期配置（不含对象字节），导入带校验。
