# FlowForge Visual Editor — Document Model

FlowForge v0.8 starts the visual drag-and-drop workflow editor with a
dependency-free document-model package under `src/flowforge/editor/`. This
iteration covers immutable geometry, the editor document graph, and stable
JSON serialization. Canvas interaction, undo/redo, layout, and editor UI
adapters will be documented in later rounds.

All public symbols are exported from `flowforge.editor`.

## Package Layout

| File | Responsibility |
| --- | --- |
| `geometry.py` | `Point`, `Size`, `Rect`, `Viewport`, coordinate transforms, and grid snapping |
| `document.py` | `EditorPort`, `EditorNode`, `EditorEdge`, `EditorGroup`, `EditorDocument`, validation, and pure updates |
| `serialization.py` | Dictionary and JSON round-trips, compatibility parsing, path-aware errors, and content hashing |
| `layout.py` | Deterministic Sugiyama-lite layered DAG layout and result application |
| `routing.py` | Orthogonal edge routing, obstacle detours, and path geometry helpers |
| `selection.py` | Point/marquee hit testing, node alignment, and equal distribution |
| `minimap.py` | Fit projection, viewport/thumbnail mapping, and density heatmaps |
| `errors.py` | `EditorError` hierarchy with stable error codes |
| `_core.py` | Private finite-number, JSON freezing, timestamp, and path helpers |
| `_validation.py` | Private sequence normalization and document graph validation |
| `__init__.py` | Public exports |

Every implementation module stays below 650 lines and uses only the Python
3.12 standard library.

## Coordinate System and Geometry

Editor coordinates use a y-down canvas convention. `Point` stores `x`/`y`,
`Size` stores non-negative `width`/`height`, and `Rect` stores `x`/`y` plus
non-negative `width`/`height`. All numeric fields accept finite `int` or
`float` values (booleans are rejected) and normalize to `float`.

`Rect` exposes:

- `left`, `top`, `right`, `bottom`, `origin`, `size`, `center`, `area`, and
  `is_empty` computed properties.
- `contains(point_or_rect)`: inclusive edge containment for points; full
  containment for rectangles.
- `intersects(other)`: true only for positive-area overlap. Rectangles that
  merely touch on an edge do not intersect.
- `union(other)` and `intersection(other)` (returns `None` when disjoint).
- `expand(horizontal, vertical=None)` to grow or shrink all sides; shrinking
  past zero raises `EditorValidationError`.
- `translate(dx, dy)`, plus `to_dict()` / `from_dict()` helpers.

### Viewport

`Viewport(pan=Point(0, 0), zoom=1.0, width=0.0, height=0.0)` models the camera
for a finite screen canvas. `zoom` must be finite and strictly positive;
`width` and `height` must be finite and non-negative. `pan` is the screen-space
offset of the world origin and may be passed as a `Point`, `(x, y)` pair, or
mapping.

The transform is:

```text
screen = world * zoom + pan
world  = (screen - pan) / zoom
```

`world_to_screen()` and `screen_to_world()` are exact inverses. `zoom_at(anchor,
factor)` multiplies zoom around a screen-space anchor while keeping the world
point under that anchor fixed:

```text
world_anchor = screen_to_world(anchor)
new_pan      = anchor - world_anchor * new_zoom
```

`set_zoom_at(anchor, zoom)` performs the same invariant for an absolute zoom
value. `pan_by(dx, dy)` offsets pan in screen pixels; `with_pan()` sets pan
directly. `visible_rect` returns the world-space `Rect` covered by the screen
viewport, and `screen_rect` returns `Rect(0, 0, width, height)`.

### Grid Snapping

`snap(value, grid)` rounds a finite value to the nearest multiple of a finite,
positive grid size. Ties round half away from zero (`snap(2.5, 1) == 3.0`).
Decimal arithmetic is used so common grids such as `0.1` do not leak binary
floating-point artifacts (`snap(0.26, 0.1) == 0.3`).

## Document Model

Every model is a frozen, slotted dataclass with immutable tuple collections and
deeply frozen JSON mappings.

### Ports and Nodes

`EditorPort(id, label="", type="any", required=False)` declares one input or
output port. `data_type` is an alias for `type`.

`EditorNode` fields:

- `id`, `type`: required non-empty strings.
- `label`: string, default `""`.
- `position`: `Point`, default `Point(0, 0)`. Mappings and `(x, y)` pairs are
  normalized to `Point`.
- `size`: `Size`, default `Size(200, 80)`. Mappings and `(width, height)`
  pairs are normalized to `Size`.
- `config`: mapping, default `{}`. Values are deep-copied and frozen into
  read-only mappings and tuples. Keys must be strings and values must be
  JSON-compatible (finite numbers, strings, booleans, `null`, arrays, objects);
  circular values are rejected.
- `inputs` / `outputs`: tuples of `EditorPort` declarations. Entries may be
  `EditorPort`, port IDs as strings, or port mappings. Port IDs must be unique
  within each direction.
- `disabled`: strict boolean, default `False`.
- `notes`: string, default `""`.

`EditorNode.with_position(position)` returns a new node without mutating the
original. Nodes are hashable for use in sets and dictionaries.

### Edges

`EditorEdge(id, source, target, source_port="out", target_port="in", label="",
condition=None)` connects an output port on `source` to an input port on
`target`. `source_node` and `target_node` are read-only aliases for `source`
and `target`; `connection_key` returns `(source, source_port, target,
target_port)`. `condition` is an optional expression string.

### Groups

`EditorGroup(id, label="", node_ids=(), color="#6366f1", collapsed=False)`
groups selected nodes. `node_ids` are normalized to a tuple of unique,
non-empty node IDs. Group validation against the node set happens at the
document level.

### Documents

`EditorDocument` fields:

- `id`: required non-empty string.
- `name`: string, default `""`.
- `version`: integer starting at `1`, default `1`.
- `nodes`, `edges`, `groups`: immutable tuples, default `()`.
- `viewport`: `Viewport`, default `Viewport()`.
- `metadata`: JSON-compatible mapping, default `{}`, deep-copied and frozen
  like node config.
- `created`, `updated`: `datetime` or ISO-8601 string. Naive datetimes are
  interpreted as UTC and all timestamps normalize to timezone-aware UTC.
  `updated` may not precede `created`; omitting both uses the current UTC time.

Document validation enforces:

- Node, edge, and group IDs are non-empty and unique within their collection.
- Edges reject self-loops and references to missing source or target nodes.
- Edge source ports must exist in source node `outputs`; target ports must
  exist in target node `inputs`.
- An edge connection `(source, source_port, target, target_port)` may appear
  only once. Parallel edges remain valid when they use different ports.
- Every group node ID must reference an existing node.

### Pure Functional Updates

All document updates return a new `EditorDocument` with `version + 1` and a
monotonically non-decreasing `updated` timestamp while preserving `created`:

- `with_node(node)`: upsert a node by ID; existing order is preserved.
- `without_node(node_id)`: remove a node, all incident edges, and all group
  references to that node. Groups with no remaining members stay as empty
  groups.
- `move_node(node_id, position)`: set an absolute node position.
- `with_edge(edge)` / `without_edge(edge_id)`.
- `with_group(group)` / `without_group(group_id)`.
- `with_viewport(viewport)`, `with_metadata(metadata)`, `with_name(name)`.

Every update revalidates the full document. For example, replacing a node with
one that no longer declares an edge's port fails validation. Updating a
missing node, edge, or group raises `EditorNotFoundError`.

## Serialization Format

`document_to_dict(document)` returns a fresh JSON-compatible dictionary using
schema version `1`:

```json
{
  "schema_version": 1,
  "id": "doc-1",
  "name": "Flow",
  "version": 3,
  "nodes": [
    {
      "id": "start",
      "type": "trigger/manual",
      "label": "Start",
      "position": {"x": 10.0, "y": 20.0},
      "size": {"width": 180.0, "height": 72.0},
      "config": {"enabled": true},
      "inputs": [],
      "outputs": [
        {"id": "out", "label": "Output", "type": "object", "required": false}
      ],
      "disabled": false,
      "notes": ""
    }
  ],
  "edges": [
    {
      "id": "e1",
      "source": "start",
      "source_port": "out",
      "target": "notify",
      "target_port": "in",
      "label": "Send",
      "condition": "status == 'ok'"
    }
  ],
  "groups": [
    {
      "id": "g1",
      "label": "Flow",
      "node_ids": ["start"],
      "color": "#6366f1",
      "collapsed": false
    }
  ],
  "viewport": {
    "pan": {"x": 12.0, "y": 34.0},
    "zoom": 1.5,
    "width": 1280.0,
    "height": 720.0
  },
  "metadata": {"tags": ["editor"]},
  "created": "2026-01-02T03:04:05Z",
  "updated": "2026-01-02T04:05:06Z"
}
```

Timestamps serialize as UTC ISO-8601 strings ending in `Z`.

### Backward Compatibility

`document_from_dict(data)` is intentionally tolerant of additive schema
evolution:

- A missing `schema_version` defaults to `1`; unsupported versions are
  rejected with path `schema_version`.
- Unknown fields are ignored at every object level: document, node, position,
  size, port, edge, group, and viewport.
- Missing optional fields receive documented defaults (for example omitted
  node position becomes `(0, 0)`, omitted node size becomes `200 x 80`, and
  omitted edge ports become `out` / `in`).
- Port declarations may use the shorthand string form (`"out"`) in addition to
  port objects.

### Strict Types and Error Paths

Payload shape and primitive types are validated while parsing. Invalid types,
missing required fields, non-finite numbers, booleans used as numbers, and
non-JSON config values raise `EditorSerializationError` with a precise `path`.
For example, a string in the `x` coordinate of the third node reports
`nodes[2].position.x`. Error messages include the path, and
`error.to_dict()["details"]["path"]` exposes it programmatically. Semantic
document errors (such as duplicate node IDs) retain their specialized exception
types such as `EditorDuplicateError`.

`dumps(document)` writes deterministic JSON with `sort_keys=True`,
`ensure_ascii=False`, and `allow_nan=False`, preserving non-ASCII text such as
Chinese metadata literally. `loads(text)` accepts `str` or UTF-8 `bytes`,
rejects invalid JSON and `NaN` / `Infinity` constants, and returns a validated
`EditorDocument`.

### Content Hash

`document_hash(document)` returns a lowercase 64-character SHA-256 digest.
It hashes compact canonical JSON (`sort_keys=True`, `ensure_ascii=False`,
separators `(",", ":")`, `allow_nan=False`) of the full `document_to_dict()`
payload. Consequently the hash is stable across mapping key insertion order
and JSON round-trips, and changes when document content, version, timestamps,
or metadata changes. A dictionary payload is also accepted for hashing.

## Errors

| Exception | Code | Use |
| --- | --- | --- |
| `EditorError` | `EDITOR_ERROR` | Base class with `message`, frozen `details`, and `to_dict()` |
| `EditorValidationError` | `EDITOR_VALIDATION_ERROR` | Invalid geometry, model fields, graph references, or operations |
| `EditorLayoutError` | `EDITOR_LAYOUT_ERROR` | Cyclic graph passed to layered layout; `cycle_nodes` lists cyclic node IDs |
| `EditorNotFoundError` | `EDITOR_NOT_FOUND` | Removing or moving a missing node, edge, or group |
| `EditorDuplicateError` | `EDITOR_DUPLICATE` | Duplicate node/edge/group/port IDs or edge connections |
| `EditorSerializationError` | `EDITOR_SERIALIZATION_ERROR` | Invalid payload types, JSON, schema versions, or paths |

## 自动布局与路由

All automatic layout, routing, selection, and minimap values are deterministic,
pure, and built from Python 3.12 standard-library primitives. None of these
helpers mutates an existing `EditorDocument`.

### Layered Layout

`layout_document(document, options=None, *, pinned=None)` returns a
`LayoutResult` for a DAG. `LayoutOptions` accepts:

- `direction="LR"` or `"TB"` (horizontal layers or vertical rows).
- `layer_gap`, `node_gap`, `margin`, and `component_gap`.
- `align="start" | "center" | "end"` for within-layer primary-axis alignment
  and cross-axis alignment of layer blocks.
- `barycenter_sweeps` (default `4`) pairs of down/up barycenter sweeps.
- `pinned`, an iterable of node IDs that must retain their original positions.

Longest-path layering assigns each node to `1 + max(predicted layer)` with roots
at layer `0`. Connected components are laid out independently and stacked on
the cross axis (`LR`: vertical stack, `TB`: horizontal stack). Isolated nodes
are grouped into a final flow block using `node_gap`. Within each layer,
barycenter ordering alternates downward and upward sweeps; ties preserve the
current deterministic order. `crossings` counts edge-order inversions between
adjacent layers. Unpinned nodes are shifted on the cross axis when their nominal
rectangle intersects a pinned or already-placed node, while pinned nodes stay
exact. A directed cycle raises `EditorLayoutError`; `error.cycle_nodes` and
`error.details["cycle_nodes"]` identify every node participating in a cycle.

`LayoutResult` exposes `positions` (`Mapping[str, Point]`), `bounds` (`Rect`,
including `margin`), `layers` (an ordered tuple of node-ID tuples), and
`crossings`. `apply_layout(document, result)` validates complete node coverage
and returns a new document at `version + 1` with all positions applied.

```python
result = layout_document(document, LayoutOptions(direction="LR", layer_gap=60))
updated = apply_layout(document, result)
```

### Orthogonal Routing

`port_point(rect, side)` returns the midpoint for `left`, `right`, `top`, or
`bottom` (`PortSide` is also accepted). `route_edge(source, target,
source_side="right", target_side="left", *, obstacles=(), margin=20.0)` returns
a tuple of `Point` waypoints:

- Same-row or same-column facing ports produce a two-point direct segment.
- Offset facing ports produce a four-point Z path.
- Same-side or backward-facing ports produce a U path around the outside.
- Mixed orientations produce an L path when the corner respects both port
  directions, otherwise a five-point dogleg.
- When the simple path crosses an obstacle expanded by `margin`,
  `route_edge` searches a deterministic orthogonal visibility graph built from
  port stubs, obstacle outer edges, and outside lanes, then follows the expanded
  obstacle frame. A single `Rect` may also be passed as `obstacles`.

Overlapping nodes and identical endpoint coordinates are accepted without
raising. `simplify_path` removes duplicate and redundant collinear points while
preserving direction reversals. `path_length` returns polyline length and
`path_bounds` returns the enclosing `Rect`.

`edge_waypoints(document, edge_id)` infers facing sides from node placement,
avoids every other node rectangle by default, and raises
`EditorNotFoundError` for an unknown edge. `route_all(document)` returns an
ordered `{edge_id: waypoints}` dictionary. `source_port` / `target_port` are
accepted as keyword aliases for the side arguments, and obstacles/margin may be
passed positionally after the two sides.

### Selection, Alignment, and Distribution

`hit_test(document, point)` returns the topmost node under the point (later
nodes in `document.nodes` stack above earlier ones) or `None`.
`hit_test_nodes(document, point)` returns all matches top-to-bottom.

For a marquee `Rect`, `hit_test(document, rect, mode=...)` returns matching
nodes in document order:

- `"intersect"` (aliases `"intersects"`, `"any"`) selects positive-area overlaps.
- `"contain"` (aliases `"contains"`, `"inside"`) selects nodes fully inside the
  marquee.

Both point and marquee forms accept `return_ids=True`; `marquee_select` and
`box_select` provide the rectangle-only convenience form. `align_nodes(document,
node_ids, mode, axis=None)` supports left, horizontal center, right, top,
vertical center, and bottom alignment (`center_x`/`center_y`, `middle`, and
axis aliases are accepted). `distribute_nodes(document, node_ids, axis=
"horizontal")` keeps the first and last node centers fixed and evenly spaces
intermediate centers; `spacing="gap"` instead equalizes edge gaps. All alignment
and distribution functions return a new `{node_id: Point}` mapping and never
mutate the document.

### Minimap and Density Heatmap

`minimap_bounds(document)` returns the tight union of all node rectangles.
`fit_bounds(bounds, width, height, padding=0)` (alias `fit_transform`) produces
a `FitTransform` with a uniform `scale`, centered `offset`, and exact
`world_to_map` / `map_to_world` and rectangle inverses:

```text
map_point = world_point * scale + offset
world_point = (map_point - offset) / scale
```

`Minimap(document, width=200, height=120, padding=8, grid_size=16)` (alias
`MinimapModel`, constructor helpers `Minimap.from_options` and `build_minimap`)
derives:

- `bounds`: full graph world bounds.
- `fit`, `scale`, `offset`: fitted projection.
- `node_rects` / `node_thumbnails`: read-only node-ID to thumbnail `Rect` map.
- `viewport_rect`: the document viewport's visible world rectangle projected
  into minimap coordinates; `clipped_viewport_rect` clips it to the canvas.
- `world_to_minimap`, `minimap_to_world` (optionally `clamp=True`), and
  `map_viewport` for click-to-world and viewport projection.

`compute_heatmap(document, rows=4, cols=6, bounds=None, grid_size=None)` (aliases
`minimap_heatmap`, `heatmap`) returns a `Heatmap` with row-major `counts`,
normalized `densities`, `max_count`, `total`, `peak`, and `to_dict()`. Each node
contributes to every cell whose rectangle it overlaps; zero-area nodes
contribute to the cell containing their center. When `grid_size` is supplied,
row/column counts are derived from it. `Minimap.heatmap()` derives default
row/column counts from `height`/`width` and `grid_size`.

## 操作与撤销历史

`operations.py` 提供不可变、可序列化的编辑命令；每条命令都只返回新的
`EditorDocument`，不会修改输入文档。所有命令实现统一的 `Operation` 接口：

- `apply(document)` 校验并应用命令；基础命令成功时版本递增一次，复合/批处理
  按子命令顺序推进版本。
- `invert(document_before)` 根据应用前文档生成逆命令。
- `describe()` 返回适合历史面板展示的文本。
- `to_dict()` / `from_dict(payload)` 完成 JSON 兼容往返；顶层还可使用
  `operation_to_dict(operation)` 与 `operation_from_dict(payload)`。
- 命令的构造、解析与应用失败统一抛出 `EditorOperationError`；该异常携带
  `operation` 和结构化 `details`，而不是泄漏底层 `TypeError` 或验证异常。

内置命令如下：

- `AddNode(node)` / `RemoveNode(node_id)`：新增节点，或删除节点并级联删除
  关联边、清理所有分组中的该节点引用。`RemoveNode.invert()` 会捕获节点、
  关联边和包含该节点的完整分组快照并返回 `RestoreNode`；恢复时一次性校验并
  提交文档。
- `MoveNodes.relative(node_ids, dx, dy)`（别名 `by`、`from_delta`）与
  `MoveNodes.absolute(positions)`（别名 `to`、`from_positions`）：前者按
  增量移动，后者将节点设置到绝对坐标。`targets` 中的节点集合必须与
  `node_ids` 一致，不能与增量混用；重复节点 ID 会被规范化。
- `UpdateNodeConfig(node_id, patch, delete_keys=())`：按键合并节点配置。
  在 `patch` 中使用 `DELETE` 标记，或通过 `delete_keys`，都会删除对应键；
  删除优先于同键赋值。`invert()` 会恢复旧值并删除本次新增的键。
- `RenameNode(node_id, label)`：修改节点标签。
- `AddEdge(edge)` / `RemoveEdge(edge_id)`：新增或删除连线，结果会经过完整文档
  图校验；重复边 ID、重复端口连接、缺失端点或非法端口都会失败。
- `AddGroup(group)` / `RemoveGroup(group_id)`：新增或删除分组；分组引用的节点
  必须存在。
- `SetViewport(viewport)`：替换视口，构造时也接受视口映射。
- `CompositeOperation(operations)`：顺序执行子命令。单条命令始终基于不可变
  文档运行，因此任一子命令失败时不会留下部分结果；`invert()` 按逆序组合各
  子命令的逆操作。空复合操作允许存在，表示无变化。
- `BatchOperation(operations)`：原子批处理，语义与 `CompositeOperation` 相同，
  但拒绝空批次。

示例：

```python
from flowforge.editor import (
    BatchOperation,
    DELETE,
    MoveNodes,
    UpdateNodeConfig,
    operation_from_dict,
    operation_to_dict,
)

operation = BatchOperation((
    UpdateNodeConfig("http", {"timeout": 30, "legacy": DELETE}),
    MoveNodes.relative(["http"], 40, 0),
))
updated = operation.apply(document)
restored = operation.invert(document).apply(updated)

payload = operation_to_dict(operation)
assert operation_from_dict(payload) == operation
```

### 撤销、重做与容量

`EditorHistory(document, *, capacity=100, max_entries=None, max_size=None,
coalesce_moves=False, clock=None)` 维护有界撤销/重做栈。`max_entries` 是
`capacity` 的别名，`max_size` 的优先级高于两者；容量必须为正整数。`clock`
用于注入 UTC 时间来源。

- `execute(operation)` 应用命令并记录包含前后文档镜像与时间戳的
  `HistoryEntry`，返回新文档；失败命令不会写入历史。
- `undo()` 应用最近记录的逆操作并把条目移入重做栈；`redo()` 重新应用该命令。
  撤销和重做同样通过文档更新产生 `version + 1`，从而保持版本单调递增。
- 执行新命令会清空重做栈。超过 `capacity` 时淘汰最旧的撤销条目，但历史
  序号继续递增；`undo_stack` 按从旧到新返回，`redo_stack` 按从近到远返回。
- `jump_to(index)` 在可用历史边界间移动：`0` 表示当前保留历史的最早状态，
  `len(undo_stack) + len(redo_stack)` 表示最新状态。越界、负数、布尔值或
  非整数索引都会抛出 `EditorOperationError`。
- `clear()` 丢弃全部历史并把序号重置为 1，但保留当前文档。
- `can_undo()` / `can_redo()`、`document` / `current`、`undo_stack`、`history`
  等属性便于 UI 查询当前状态。

当 `coalesce_moves=True` 时，连续、相同节点集合且同为相对或同为绝对的
`MoveNodes` 会合并为一条历史记录：相对移动累加 `dx`/`dy`，绝对移动保留最新
目标位置。若中间插入其他命令、发生撤销导致重做栈非空、节点集合不同，或
相对/绝对模式不同，则不会合并。合并记录保留原序号并更新为最新时间戳。

### 事务

`history.transaction(description=None)` 与 `history.begin_transaction()` 返回
`Transaction` 上下文管理器：

```python
with history.transaction(description="整理节点") as transaction:
    transaction.execute(RemoveNode("old"))
    transaction.execute(MoveNodes.relative(["start"], 60, 0))
```

- 事务内的多次 `execute` 只生成一条历史记录：单条命令直接记录原命令，多条
  命令合并为 `CompositeOperation`；提供 `description` 时用于覆盖历史描述。
- 正常退出且没有命令时不会产生历史记录；正常提交会清空重做栈。
- 上下文体内抛出异常时，文档回滚到进入事务前，失败事务不产生历史记录，并
  保留原有重做栈。事务内被调用方自行捕获的单条命令失败不会污染已成功步骤。
- 不支持嵌套事务，事务活动期间不能调用 `undo()` / `redo()`；事务外调用
  `Transaction.execute()` 也会抛出 `EditorOperationError`。

`HistoryEntry.to_dict()` 与 `EditorHistory.to_dict()` 只导出元数据、命令
序列化、时间戳和版本号，不嵌入完整文档快照。`EditorHistory.to_dict()` 包含
`capacity`、`coalesce_moves`、`position`、`total`、撤销/重做可用标志以及
`entries` / `redo_entries`；其中 `redo_entries` 按时间正序输出。

## 文档 Patch

`patch.py` 用结构化 `DocumentPatch` 描述两个同 ID 文档之间的可逆差异。
差异模型包括：

- `FieldChange(field, before, after, change_type)`：节点/边/组字段以及文档名称、
  视口、元数据键的变更；`change_type` 为 `added`、`removed` 或 `changed`。
- `ConfigChange(key, change_type, before, after)`：节点配置顶层键的增删改。
- `NodeChange(node_id, changes, position_before, position_after, config_changes)`：
  节点的普通字段、位置和配置键级变更集合。
- `EdgeChange(edge_id, changes)` 与 `GroupChange(group_id, changes)`：边/组的
  字段变更集合。

所有差异对象都提供 `inverted()` 与 `to_dict()` / `from_dict()`，反演会交换
`before`/`after` 并翻转 `added`/`removed` 类型。

### 计算与应用

`diff_documents(before, after)`（别名 `diff`）要求两个文档具有相同 `id`，
否则抛出 `EditorPatchConflictError`。它生成确定性的 `DocumentPatch`：

- 节点、边、组的增删与字段级变更；节点位置单独记录，配置按顶层键记录。
- 文档 `name`、`viewport` 与 `metadata` 键级变更。
- 源与目标实体顺序（`base_node_order` / `node_order` 等）以及创建、更新时间；
  仅调整实体顺序的补丁也视为非空，且 `summary()` 会将其计入
  `document_changes`。

`DocumentPatch` 使用 `schema_version = 1`；`to_dict()` 输出完整 JSON 兼容结构，
`from_dict()` 会校验模式版本、必填字段和集合形状。`summary()` 返回节点、边、
组的 `added`/`removed`/`changed` 计数、`document_changes`、总计 `total` 与
`has_changes`；`is_empty` 是 `has_changes` 的反义属性。

`apply_patch(document, patch)` 在原子构建并完整校验结果文档前，先检查文档 ID
与 `base_version`。ID 或版本不匹配会抛出 `EditorPatchConflictError`，其
`expected_version`、`actual_version` 和 `details["reason"]` 可用于冲突处理。
应用失败不会修改输入文档；缺失实体、重复实体、非法字段、顺序不匹配或结果图
非法都会抛出 `EditorOperationError`。

```python
from flowforge.editor import apply_patch, diff_documents, invert_patch

patch = diff_documents(before, after)
assert apply_patch(before, patch) == after

inverse = invert_patch(patch, after)
assert apply_patch(after, inverse) == before
```

### 逆 Patch 与冲突

`invert_patch(patch, document=None)` 返回从 `target_version` 回到
`base_version` 的反向补丁：交换新增/删除实体、反演全部字段与配置变更、交换
顺序与时间戳，并把版本号对调。可选参数 `document` 用于确认当前文档 ID 与
`target_version` 匹配；不匹配时抛出 `EditorPatchConflictError`。原补丁与逆补丁
都可继续 `to_dict()` / `from_dict()` 往返序列化。

## 编译与诊断

`Diagnostic` 描述一条结构诊断，包含 `code`、`severity`（`error` /
`warning` / `info`）、`message`，以及可选的 `node_id`、`edge_id` 与
`suggestion`。`Diagnostic.to_dict()` 输出可直接序列化的字典。

`lint(document)` 返回按严重级别、`code`、`node_id` 稳定排序的诊断元组：

- `CYCLE_DETECTED`（error）：检测有向环，并在消息中给出环路径。
- `EMPTY_DOCUMENT`（error）：文档没有任何节点。
- `ISOLATED_NODE`（warning）：节点没有任何入边或出边。
- `DUPLICATE_LABEL`（warning）：多个非空节点 label 相同。
- `UNREACHABLE_NODE`（warning）：节点无法从任何无入边入口到达。
- `DEAD_END_NODE`（warning）：节点没有出边。
- `DISABLED_NODE_CONNECTED`（info）：disabled 节点仍有连接。
- `NODE_OVERLAP`（warning）：两个节点的矩形区域相交。

`has_errors(diagnostics)` 在任意诊断的 severity 为 `error` 时返回 `True`。

`compile_document(document, *, disabled_policy="skip")` 先执行 `lint`；
若存在 error 则返回 `ok=False` 且 `workflow=None`。否则按策略处理 disabled
节点：`skip` 跳过 disabled 节点并移除其全部关联边（不桥接上游与下游）、
`error` 为每个 disabled 节点产生 `DISABLED_NODE` error 并使编译失败、
`include` 将 disabled 节点及其边保留在编译结果中。

`CompiledWorkflow` 包含 `document_id`、`document_version`、`order`、
`dependencies`、`node_configs`、`entry_nodes`、`exit_nodes` 与
`source_hash`。`order` 使用确定性 Kahn 拓扑排序（始终选择字典序最小节点），
`dependencies` 为每个节点的直接上游集合。`CompileResult` 包含 `ok`、
`workflow` 与 `diagnostics`，其 `to_dict()` 将诊断与工作流一并转换为普通字典。

```python
from flowforge.editor import compile_document, has_errors, lint

diagnostics = lint(document)
if not has_errors(diagnostics):
    result = compile_document(document, disabled_policy="skip")
    payload = result.to_dict()
```

## 导入导出与协作

`interchange.py` 提供三种文档交换格式，导入统一返回
`ImportResult(document, warnings, stripped_fields)`。

### 原生包与通用图

- `export_native(document)` 输出 `format="flowforge-editor"`、
  `schema_version`、UTC `exported_at`、`checksum`、`document` 与
  `stripped_fields`。`checksum` 是规范化 JSON（键排序、紧凑分隔）文档的
  SHA-256；`import_native` 校验失败会抛出 `EditorSerializationError`，
  模式版本不同则记录 warning。
- `export_generic(document)` / `import_generic(data)` 使用便携图结构：
  `nodes[{id, type, label, x, y, data}]` 与
  `edges[{id, source, target, source_port, target_port}]`。文档级元数据与
  组保存在可选的 `document` 字段；导入时会为缺失的边端口声明补齐端口。
- `export_n8n(document)` / `import_n8n(data)` 输出
  `nodes[{name, type, position, parameters}]` 和
  `connections{name:{main:[[{node, type, index}]]}}`。节点显示名自动唯一化，
  连接引用唯一名称；已知 n8n 类型映射为编辑器类型，未知类型保留为
  `generic` 节点并在 `warnings` 中报告。可选 `flowforge` 元数据用于无损往返
  文档、节点、边和组信息。

所有导出都会递归剥离 `config` 中的凭据类键（如 `credentials`、`apiKey`、
`api_key`、`password`、`secret`、`token` 等），并在 `stripped_fields` 中
报告路径（例如 `nodes[0].config.api_key`）；外部导入遇到同类键也会剥离并
记录路径。

```python
from flowforge.editor import export_native, import_native

payload = export_native(document)
result = import_native(payload)
assert result.document == document
```

### 在线状态与合并

- `Presence` 保存 `user_id`、确定性 `color`、`cursor`、`selection` 与
  `last_seen`；`PresenceTracker(clock=..., ttl=...)` 支持 `join`、`leave`、
  `update`、`touch` 与 `expire`，过期与时间戳均使用注入时钟。
- `VersionVector` 是稀疏向量时钟，支持 `increment`、`merge`、
  `merge_inplace`、`compare`（`equal` / `before` / `after` /
  `concurrent`）、`dominates` 与 `concurrent`。
- `merge_documents(base, ours, theirs, strategy="ours"|"theirs")` 对节点、
  边、组执行三方合并。单边字段变更自动合并并记入 `auto_merged`；双边修改同
  一字段写入 `Conflict(kind="field")`；删除与修改冲突写入
  `Conflict(kind="delete_modify")`，按策略保留一侧分辨率。返回值
  `MergeResult(document, conflicts, auto_merged)` 的版本号递增，且会补齐
  存活边所需端口、清理悬空边与组引用。
