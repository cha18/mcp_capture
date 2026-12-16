"""OKF capture server (FastMCP).

One tool, capture_conversation: stores a full, detailed record of a conversation for the OKF knowledge base
and starts the worker (GitHub Actions) to turn it into proposals for review. Nothing is written to the
knowledge base directly; every change is reviewed in the OKF app first.

Environment:
  UPSTASH_REDIS_REST_URL, UPSTASH_REDIS_REST_TOKEN   the OKF store
  OKF_WORKER_TOKEN       fine-grained token: okf-system repo only, Actions read/write
  OKF_WORKER_REPO        default cha18/okf-system
  OKF_WORKER_WORKFLOW    default worker.yml
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv
from fastmcp import FastMCP
from pydantic import Field
from upstash_redis import Redis

load_dotenv()

MAX_TITLE = 200
MAX_CONTENT = 200_000
MAX_TAGS = 8

mcp = FastMCP("OKF Capture")
_redis: Redis | None = None


def _store() -> Redis:
    global _redis
    if _redis is None:
        _redis = Redis.from_env()
    return _redis


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:30]


def _start_worker(capture_id: str) -> bool:
    token = os.environ.get("OKF_WORKER_TOKEN")
    if not token:
        return False
    repo = os.environ.get("OKF_WORKER_REPO", "cha18/okf-system")
    workflow = os.environ.get("OKF_WORKER_WORKFLOW", "worker.yml")
    try:
        r = httpx.post(
            f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "okf-capture"},
            json={"ref": "main", "inputs": {"kind": "extract", "item": capture_id}},
            timeout=15,
        )
        return r.status_code == 204
    except httpx.HTTPError:
        return False


def save_capture(title: str, content: str, tags: list[str] | None = None, source: str = "claude") -> dict:
    title = " ".join((title or "").split())[:MAX_TITLE] or "Untitled conversation"
    content = (content or "").strip()
    if not content:
        return {"status": "error", "error": "content is empty"}
    if len(content) > MAX_CONTENT:
        return {"status": "error", "error": f"content is longer than {MAX_CONTENT} characters; split it into two captures"}
    clean_tags = [t for t in (_slug(t) for t in (tags or [])) if t][:MAX_TAGS]

    capture_id = f"cap_{uuid.uuid4().hex[:8]}"
    record = {
        "id": capture_id,
        "title": title,
        "content": content,
        "tags": clean_tags,
        "source": source[:40],
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    try:
        store = _store()
        store.set(f"capture:{capture_id}", json.dumps(record))
        store.sadd("captures:pending", capture_id)
    except Exception as e:
        return {"status": "error", "error": f"could not save the capture: {type(e).__name__}"}

    started = _start_worker(capture_id)
    return {
        "status": "success",
        "capture_id": capture_id,
        "message": (
            f"Saved '{title}' ({len(content):,} characters). "
            + ("Extraction has started; the project will appear on the OKF app home page with a Needs review pill in a few minutes."
               if started else
               "It will be extracted by the next worker run; the project will then appear on the OKF app home page with a Needs review pill.")
        ),
    }


@mcp.tool()
def capture_conversation(
    title: str = Field(description="Short, specific title for what the conversation covered, e.g. 'UCL societies for committee roles'."),
    content: str = Field(description=(
        "A complete, detailed record of the conversation as structured markdown (## headings per topic, bullets). "
        "NOT a summary: include every fact, name, number, price, date and deadline; every decision and the reasons "
        "for it; options considered and why they were rejected; constraints and preferences; plans and tasks with "
        "their timing or the event they wait for; and open questions. Keep qualifiers exactly ('about March to early "
        "June'). Leave out pleasantries and talk about the conversation itself. There is no length limit."
    )),
    tags: list[str] = Field(default_factory=list, description="2-6 short topic tags, e.g. ['ucl', 'friendship']."),
) -> dict:
    """Save this conversation to the user's OKF knowledge base.

    Use this when the user asks to save, capture or remember the conversation (e.g. "save this", "save this
    conversation"). The record is turned into one-line facts and note updates that the user reviews in the OKF
    app before anything enters the knowledge base, so be thorough: detail that is left out cannot be recovered.

    Keep the record out of the main chat when you can: if you can start a subagent that inherits this
    conversation (e.g. Claude Code's Agent tool with subagent_type "fork"), do not call this tool yourself.
    Delegate instead: ask the subagent to write the record, call this tool once, and reply with only
    "Saved '<title>' (<capture_id>)". Never delegate to a fresh subagent that cannot see the conversation.
    If no such subagent is available, call this tool directly.
    """
    return save_capture(title, content, tags, source="claude")


if __name__ == "__main__":
    mcp.run()
