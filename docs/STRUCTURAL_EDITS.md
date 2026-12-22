# Deterministic symbol edits

The existing `kitt_runtime` operation `repo.edit_symbol` edits one inspected
symbol inside the workspace. It never chooses a writable target from a fuzzy
repository-wide name match. Use the exact `symbol_id` from inspection, or
provide `path` and the symbol's qualified name. Models can request the
argument schema with `runtime.capabilities`; no additional tool is required.

| Action | Payload | Scope |
|---|---|---|
| `replace` (default) | `replacement` | Existing full-symbol replacement. |
| `replace_text` | `search`, `replacement` | One exact occurrence inside the symbol, never a global file replacement. |
| `replace_body` | `replacement` | Python function, method or class suite. Preserve the original signature and decorator; use the file's existing indentation. |
| `rename_local` | `old_name`, `new_name` | Python function-local loads, assignments and deletions; leaves attributes, comments and literal strings untouched. |

For example:

```json
{
  "operation": "repo.edit_symbol",
  "arguments": {
    "symbol_id": "src/score.py::Score::compute",
    "action": "rename_local",
    "old_name": "n",
    "new_name": "item_count"
  }
}
```

The host binds authorization to the entire file's SHA-256 and to the exact
symbol bytes. An edit that changed during approval is declined, even if an
unrelated part of that file changed. Paths, grants and ownership are checked
by the existing runtime. The editor updates only the selected region, without
running a formatter over adjacent code. It preserves newline convention and
existing regular-file permissions on POSIX. Compilation and the existing
post-edit gate verify the change; a validation or undo-journal failure rolls
back only if the edited bytes are still current. Results contain hashes and
counts rather than the whole source file.

Python uses the standard AST and lexical symbol table. The local rename
intentionally refuses parameters, imports, missing or colliding names, nested
scopes, common reflection constructs, exception binders and pattern binders.
This is not a workspace-wide rename or a runtime semantic proof. Inline
Python suites use an exact text replacement rather than a body rewrite.
Other languages can use a native-parser symbol span and the existing post-edit
validation; Python-only transforms do not pretend to support them. LSP
queries remain read-only and no server-supplied workspace edits are applied.
