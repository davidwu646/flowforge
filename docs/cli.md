# FlowForge CLI

The CLI entry point is `python -m flowforge.cli`. Existing workflow commands
remain unchanged; `editor` adds JSON editor-document tooling.

## Editor Commands

```text
python -m flowforge.cli editor validate DOC.json
python -m flowforge.cli editor compile DOC.json
python -m flowforge.cli editor layout DOC.json [OUT.json] [-o OUT.json]
python -m flowforge.cli editor export DOC.json FORMAT
python -m flowforge.cli editor import INPUT.json FORMAT OUT.json
python -m flowforge.cli editor stats DOC.json
```

`FORMAT` is `generic`, `n8n`, or `native` (short aliases are accepted).
`--format/-f` and `--output/-o` are also available where applicable.

### Behavior and Exit Codes

- `validate` loads the document, runs `lint`, and returns `1` when any
  diagnostic has `error` severity. Warnings alone return `0`.
- `compile` prints the deterministic compile payload (`ok`, `workflow`,
  `diagnostics`). Failed compilation returns `1`.
- `layout` computes deterministic layout and writes the updated document back
  to `OUT.json` (or the input path when omitted); it prints summary bounds,
  layers, and crossings.
- `export` writes `generic`, `n8n`, or `native` JSON to stdout.
- `import` converts `generic`, `n8n`, or `native` JSON into a native editor
  document at `OUT.json` and prints warnings/artifact counts.
- `stats` prints node, edge, and group counts plus tight node bounds.
- Successful commands return `0`; compilation/lint errors return `1`; file,
  JSON parse, document validation, format, and import errors return `2` with
  a friendly JSON error payload.
