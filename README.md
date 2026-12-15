# mcp_capture

FastMCP server with one tool, `capture_conversation`, that saves a full record of a Claude conversation to the
OKF store (Upstash) and starts the OKF worker on GitHub Actions. Proposals then appear in the OKF app for review.

Environment: `UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN`, `OKF_WORKER_TOKEN` (fine-grained,
okf-system only, Actions read/write). See `main.py`.
