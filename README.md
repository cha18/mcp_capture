# mcp_capture

FastMCP server for saving Claude conversations to the OKF knowledge base.

- `okf_vault_context(about)`: the projects, notes and most related existing facts, read from the `vault:index`
  the OKF worker keeps in the store, so the chat can reuse projects/notes and edit existing facts by id.
- `capture_conversation(title, topics, tags)`: saves the conversation as facts grouped by topic (extracted by the
  chat, so the worker needs no model call to extract) plus a rendered markdown copy as the source note, then
  starts the OKF worker on GitHub Actions. `content` (a markdown record) is still accepted as a fallback.

Environment: `UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN`, `OKF_WORKER_TOKEN` (fine-grained,
okf-system only, Actions read/write). See `main.py`.
