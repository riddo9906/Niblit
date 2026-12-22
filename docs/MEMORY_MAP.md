# Workspace and memory map

Niblit keeps one memory ledger and one governed tool executor. The workspace map is a read-only, on-demand view of the configured folders. It is not a second index or store.

## Folders

By default the map reads:

- `<AIOS>/workspace`
- `<repo>/docs`

Set `NIBLIT_WORKSPACE_MAP_ROOTS` to a JSON array or path list to override them. Set `NIBLIT_WORKSPACE_ROOTS` or `NIBLIT_WORKSPACE_ROOT` for workspace tool roots. Set `NIBLIT_CORE_URL` for the Memory Desk Core link.

## Tools

- `workspace_map`: bounded file list with path, size, sha256, title, headings and links.
- `workspace_read_json`, `workspace_read_html`, `workspace_read_table`: bounded readers for JSON, HTML/HTM and CSV/XLSX.
- `memory_map`: search saved `task_summary` and `workspace_note` records.
- `memory_remember`: save a model-written summary or note with provenance. No per-write approval. The record can be deleted through the same memory API.

## Memory Desk routes

- `POST /api/local-tutor/note`: save one unverified summary/note for the local scope.
- `POST /api/local-tutor/map`: retrieve only summary/note records.
- `GET /api/records?kind=task_summary`: filter the ledger by kind.
- `DELETE /api/memory/records/{record_id}` on Core: delete one record through the canonical memory API.

## Chat behavior

- A finished chat turn writes one record keyed by a normalized request ID.
- A completed tool task, or an explicit "remember this / save this" request, saves a task summary from the model answer text.
- The UI shows "Saved to memory" with a delete control.
- When a tool fails and no tool succeeded, Core reports the failure and does not ask the model to invent file content.
