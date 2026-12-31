# Workflow Search

`flowforge.search` is a dependency-free in-memory full-text search package for
workflows and related documents. It provides tokenization, query parsing,
weighted BM25 ranking, phrase and prefix matching, field filters, pagination,
escaped highlighting, serialization, and incremental workflow synchronization.

## Tokenization

`tokenize(text, field=None, stop_words=None, stem=True)` returns immutable
`Token` objects carrying the normalized `term`, ordinal `position`, raw
character `start`/`end` offsets, original `raw` text, and optional `field`.

- English words are lower-cased and passed through conservative suffix
  stripping (`-s`, `-es`, `-ies`, `-ing`, `-ed`, `-ied`, `-ly`).
- Chinese text is split into overlapping character bigrams. For example,
  `流程引擎` produces `流程`, `程引`, and `引擎`.
- Built-in English and Chinese stop words are removed by default. Pass
  `stop_words=[]` to disable filtering or provide a custom iterable.
- Ordinal positions are preserved across removed stop words and punctuation so
  phrase queries retain token-gap semantics.

## Query syntax

Use `parse_query(text)` to produce a typed query AST:

| Syntax | Meaning |
| --- | --- |
| `deploy workflow` | Implicit `AND` |
| `deploy AND workflow` | Conjunction |
| `deploy OR rollback` | Disjunction |
| `NOT draft` / `-draft` | Negation |
| `(deploy OR rollback) AND prod` | Grouping |
| `"quick brown"` | Ordered phrase |
| `title:deploy` | Field-restricted term |
| `title:"quick brown"` | Field-restricted phrase |
| `title:(deploy OR rollback)` | Field-scoped expression |
| `work*` | Prefix wildcard |

Operator precedence is `NOT`, then `AND` (including implicit adjacency), then
`OR`. Syntax errors raise `QuerySyntaxError` with a `position` attribute and
details containing the offending query and offset.

## Inverted index

`InvertedIndex` stores documents under fields such as `title`, `tags`, and
`body`. Default field weights are `title=3.0`, `tags=2.0`, and `body=1.0`; pass
`field_weights` to override them. BM25 parameters `k1` and `b` are configurable.

```python
from flowforge.search import InvertedIndex

index = InvertedIndex(k1=1.2, b=0.75, max_wildcard_expansions=100)
index.add("wf-1", {"title": "Deploy service", "tags": ["ops"], "body": "deploy apps"})
index.add("wf-2", {"title": "Billing service", "tags": ["finance"], "body": "invoice billing"})

result = index.search("deploy", filters={"tags": "ops"}, page=1, page_size=20)
print(result.total, result[0].id, result[0].score, result[0].highlights)
```

Documents can be added with `add`, replaced with `update`, inserted or replaced
with `upsert`, and removed with `remove`. `to_dict()` / `from_dict()` round-trip
the index configuration and source documents.

### Filters

Pass `filters` as a mapping, a `FieldFilter`, or an iterable of filters. Mapping
values support scalar equality, lists for `in`, operator mappings, and tuple
conditions:

```python
index.search(
    "deploy",
    filters={
        "status": "active",
        "priority": {"gte": 2, "lt": 5},
        "tags": ["ops", "release"],
        "metadata.owner": "alice",
    },
)
```

Supported operators are `eq`, `ne`, `gt`, `gte`, `lt`, `lte`, `in`, `nin`,
`between`, and `contains`. Dotted paths traverse nested mappings. ISO-8601
strings, `date`, and `datetime` values are normalized for ordered comparisons.

### Sorting, pagination, and highlights

`search` returns a `SearchResult`, which is a sequence of `SearchHit` values and
also exposes `hits`, `total`, `page`, `page_size`, and `has_more`. Sort with
`sort="relevance"` (default), `sort="time"` (newest first), or `sort="time_asc"`.
`total` is counted before pagination.

Highlights are generated per field as tuples of snippets. Matches are wrapped
in `<mark>`, contextual windows are merged, and every non-mark text segment is
HTML-escaped, so document content cannot inject markup. Configure snippet size
with `context_chars`, fragment count with `max_fragments`, and disable
highlighting with `highlight=False`.

### Suggestions and statistics

`suggest(prefix, limit=10)` expands a prefix against the indexed vocabulary and
ranks terms by corpus frequency. `suggest_detailed` returns `Suggestion` values
with frequencies. `stats()` returns document count, unique term count, total
token count, average document length, and per-field statistics.

## Workflow service

`WorkflowSearchService` indexes `WorkflowDefinition`, `EditorDocument`, or
mapping-shaped workflows. It stores workflow metadata in filterable fields and
indexes the workflow title, tags, description/body, node labels, node types, and
recursive configuration **keys**. Configuration values are deliberately not
indexed or exposed in node summaries.

```python
from flowforge.search import WorkflowSearchService

service = WorkflowSearchService()
service.upsert(workflow)
result = service.search("retry", filters={"status": "active"})
suggestions = service.suggest("ret")

service.delete("wf-1")
report = service.sync(workflows, delete_missing=True)
```

`upsert` returns `"created"`, `"updated"`, or `"unchanged"` by comparing a
canonical content fingerprint. `sync` reports created, updated, unchanged, and
deleted counts, and can remove workflows missing from the supplied collection.
When a workflow has no explicit `updated_at`/`updated` timestamp, the service
uses its clock on creation and on content changes, and preserves the existing
timestamp for unchanged records.

## Serialization and validation

`InvertedIndex.to_dict()` emits a JSON-compatible payload containing a format
version, index configuration, and source documents. `from_dict()` validates the
version and rebuilds postings deterministically. Invalid BM25 parameters, page
sizes, filter operators, timestamps, and malformed query syntax raise structured
`SearchError` subclasses.
