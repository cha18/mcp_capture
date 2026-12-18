"""OKF capture server (FastMCP).

Two tools:
- okf_vault_context: what the knowledge base already holds (projects, notes, related facts), read from the index
  the OKF worker keeps in the store.
- capture_conversation: saves the conversation as typed, linked facts grouped by topic (extracted by the chat itself,
  so the worker needs no model call to extract them) and starts the worker, which files them; each project's
  document is rendered from its facts and links.
  Nothing is written to the vault from here.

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
from typing import Literal

from pydantic import BaseModel, Field
from upstash_redis import Redis

load_dotenv()

MAX_TITLE = 200
MAX_CONTENT = 200_000
MAX_TAGS = 8
MAX_FACTS = 400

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


def save_capture(title: str, content: str, tags: list[str] | None = None, source: str = "claude",
                 facts: list[dict] | None = None) -> dict:
    title = " ".join((title or "").split())[:MAX_TITLE] or "Untitled conversation"
    content = (content or "").strip()
    if not content:
        return {"status": "error", "error": "content is empty"}
    if len(content) > MAX_CONTENT:
        return {"status": "error", "error": f"content is longer than {MAX_CONTENT} characters; split it into two captures"}
    if facts is not None and len(facts) > MAX_FACTS:
        return {"status": "error", "error": f"more than {MAX_FACTS} facts; split it into two captures"}
    clean_tags = [t for t in (_slug(t) for t in (tags or [])) if t][:MAX_TAGS]

    capture_id = f"cap_{uuid.uuid4().hex[:8]}"
    record = {
        "id": capture_id,
        "title": title,
        "content": content,
        "tags": clean_tags,
        "source": source[:80],
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if facts is not None:
        record["facts"] = facts
    try:
        store = _store()
        store.set(f"capture:{capture_id}", json.dumps(record))
        store.sadd("captures:pending", capture_id)
    except Exception as e:
        return {"status": "error", "error": f"could not save the capture: {type(e).__name__}"}

    started = _start_worker(capture_id)
    what = f"{len(facts)} facts" if facts is not None else f"{len(content):,} characters"
    return {
        "status": "success",
        "capture_id": capture_id,
        "message": (
            f"Saved '{title}' ({what}). "
            + ("Processing has started; it will appear on the OKF app home page in a few minutes."
               if started else
               "It will be processed by the next worker run, then appear on the OKF app home page.")
        ),
    }


# ---------------- what already exists (the chat cannot see the vault) ----------------

MAX_CONTEXT_FACT_CHARS = 6000
MAX_OUTLINE_CHARS = 9000


def vault_context(about: str) -> dict:
    try:
        raw = _store().get("vault:index")
    except Exception as e:
        return {"status": "error", "error": f"could not read the knowledge base index: {type(e).__name__}"}
    index = json.loads(raw) if raw else {"projects": [], "docs": [], "facts": []}
    words = {w for w in re.findall(r"[a-z0-9]+", (about or "").lower()) if len(w) > 3}
    scored = sorted(index["facts"], key=lambda f: -sum(w in f"{f[1]} {f[2]}".lower() for w in words))
    lines, total = [], 0
    for fid, project, text, docs in scored:
        line = f"{fid} | {project} | {text} | {', '.join(docs)}"
        if total + len(line) > MAX_CONTEXT_FACT_CHARS:
            continue
        lines.append(line)
        total += len(line)
    outlines = index.get("outline") or {}
    if outlines:  # newer index: whole projects, most relevant first, so facts can link to anything in them
        ranked = sorted(outlines, key=lambda slug: -sum(w in f"{slug} {' '.join(outlines[slug])}".lower() for w in words))
        shown, total = {}, 0
        for slug in ranked:
            size = sum(len(x) for x in outlines[slug])
            if shown and total + size > MAX_OUTLINE_CHARS:
                break
            shown[slug] = outlines[slug][: max(1, (MAX_OUTLINE_CHARS - total) // 60)] if size > MAX_OUTLINE_CHARS else outlines[slug]
            total += sum(len(x) for x in shown[slug])
        return {
            "status": "success",
            "projects": [f"{slug}: {title}" for slug, title in index["projects"]] or ["(none yet)"],
            "topics": {slug: (index.get("topics") or {}).get(slug, []) for slug in shown},
            "existing_facts": {slug: lines_ for slug, lines_ in shown.items()} or {"(none yet)": []},
            "existing_facts_note": ("Every fact of the projects most related to the topic (others: only their name). "
                                    "Format: id | type | topic | text | links. Link new facts to these ids, reuse "
                                    "these topic names, and edit or remove facts by id."),
        }
    return {
        "status": "success",
        "projects": [f"{slug}: {title}" for slug, title in index["projects"]] or ["(none yet)"],
        "notes": index["docs"] or ["(none yet)"],
        "existing_facts": lines or ["(none yet)"],
        "existing_facts_note": (f"{len(lines)} of {len(index['facts'])} facts, the most relevant to the topic. "
                                "Format: id | project | text | notes."),
    }


@mcp.tool()
def okf_vault_context(
    about: str = Field(description="A few words naming what the conversation covered, e.g. 'UCL tech societies committee roles'."),
) -> dict:
    """What the user's OKF knowledge base already holds: projects, their topics, and every fact of the projects
    most related to `about`. Call this once before capture_conversation so you can reuse projects and topics, link
    new facts to existing ones, avoid repeating facts, and update or remove existing facts by id."""
    return vault_context(about)


# ---------------- saving ----------------

class CaptureLink(BaseModel):
    rel: Literal["so", "because", "but", "instead", "replaces"] = Field(description=(
        "how THIS fact relates to `to`. so: this follows from it. because: this is a reason for it. but: this is a "
        "caveat, risk or tension for it. instead: this is an alternative that was considered and rejected in favour "
        "of it. replaces: this supersedes it (a change of mind; the old fact stays as the rejected alternative)"))
    to: str = Field(description="the other fact: its `ref` in this capture, or an existing fact id from okf_vault_context")


class CaptureFact(BaseModel):
    text: str | None = Field(None, description=(
        "ONE self-contained claim (understandable later without the conversation). Required except for remove/complete."))
    headline: str | None = Field(None, description=(
        "2-5 words naming what this fact is about, so the user can scan reviews quickly, e.g. 'DSS nomination "
        "deadline'. Not a sentence."))
    op: Literal["add", "edit", "remove", "complete"] = Field("add", description=(
        "add a new fact; edit / remove / complete an existing fact given by fact_id (only when the conversation "
        "changes it, says it is no longer true, or a task is done)"))
    fact_id: str | None = Field(None, description="id of the existing fact, from okf_vault_context, for edit/remove/complete")
    review: bool = Field(description=(
        "Your call on whether the user should check this fact before it is added. true: anything you are not certain "
        "of, inferred, sensitive, a core belief, goal or decision, or something you may have misunderstood. false: "
        "blunt, plainly stated facts safe to add as they are (names, prices, dates, times, places, plain details). "
        "Tasks and changes to existing facts are always reviewed."))
    kind: Literal["premise", "detail"] = Field("detail", description=(
        "premise: about the user's identity, goals, decisions, constraints, preferences or commitments, or what a "
        "project fundamentally is about. detail: everything else, including most tasks"))
    inferred: bool = Field(False, description="true if the conversation does not actually say this and you concluded it")
    task: bool = Field(False, description="true if this is an action the user should take (imperative wording)")
    when: str | None = Field(None, description="tasks: check-from date YYYY, YYYY-MM, YYYY-MM-DD or YYYY-spring/summer/autumn/winter")
    waiting_for: str | None = Field(None, description="tasks: the event being waited for, if no date is known")
    priority: Literal["high", "medium", "low"] | None = None
    type: Literal["goal", "observation", "decision", "question", "detail"] | None = Field(None, description=(
        "goal: a goal, constraint, preference or commitment. observation: something noticed, learned or found true "
        "that the thinking builds on. decision: something chosen. question: still open. detail: plain reference "
        "information (names, prices, dates, places). Not needed for tasks"))
    ref: str | None = Field(None, description="short label (e.g. 'a1') so other facts in this capture can link to this one")
    links: list[CaptureLink] = Field(default_factory=list, description=(
        "the reasoning: link a fact to the fact it follows from, explains, qualifies, was rejected for or replaces. "
        "Observations are usually the roots: what follows from one links to it with `so`"))


class CaptureTopic(BaseModel):
    topic: str = Field(description=(
        "Short, specific heading for this group of facts (1-5 words), e.g. 'ARC Computing Club'. It becomes a section "
        "of the project's document: reuse an existing topic name from okf_vault_context when it fits."))
    project: str = Field(description="kebab-case project slug: an existing one from okf_vault_context, or a new one")
    project_title: str | None = Field(None, description="human title, only when the project is new")
    notes: list[str] = Field(default_factory=list, description="no longer used; leave empty")
    facts: list[CaptureFact]


def _flatten(topics: list[CaptureTopic]) -> list[dict]:
    out = []
    for t in topics:
        for f in t.facts:
            out.append({
                "op": f.op, "project": t.project, "project_title": t.project_title, "block_id": f.fact_id,
                "text": f.text, "task": f.task, "when": f.when, "trigger": f.waiting_for, "priority": f.priority,
                "docs": t.notes, "group": t.topic, "headline": f.headline, "kind": f.kind, "basis": "inferred" if f.inferred else "stated",
                "review": f.review, "type": f.type, "ref": f.ref,
                "links": [link.model_dump() for link in f.links],
                "why": "from the conversation", "confidence": "high",
            })
    return out


def _render(topics: list[CaptureTopic]) -> str:
    """The saved conversation, as readable markdown: one section per topic."""
    parts = []
    for t in topics:
        lines = [f"## {t.topic}", ""]
        for f in t.facts:
            label = {"edit": "Updated: ", "remove": "No longer true: ", "complete": "Done: "}.get(f.op, "")
            body = f.text or f.fact_id or ""
            if f.task:
                timing = f" (from {f.when})" if f.when else (f" (waiting for {f.waiting_for})" if f.waiting_for else "")
                lines.append(f"- [{'x' if f.op == 'complete' else ' '}] {label}{body}{timing}")
            else:
                lines.append(f"- {label}{body}{' (inferred)' if f.inferred else ''}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


@mcp.tool()
def capture_conversation(
    title: str = Field(description="Short, specific title for what the conversation covered, e.g. 'UCL societies for committee roles'."),
    topics: list[CaptureTopic] = Field(default_factory=list, description=(
        "EVERYTHING worth keeping from the conversation, as facts grouped by topic. This is the only record kept, "
        "so it must be complete and in depth, NOT a summary: every fact, name, number, price, date and deadline; "
        "every decision AND its reasons; options considered and why they were rejected; constraints and "
        "preferences; insights, explanations and how ideas connect; plans and tasks with their timing or the event "
        "they wait for; and open questions. Capture where the thinking ended up, not the route: drop misunderstandings, "
        "corrections, rephrasings and abandoned tangents, and keep an alternative only if it was seriously considered "
        "(as its own fact, linked with `instead`). One claim per fact (split lists); a reason is its own fact, linked "
        "to what it explains, so the reasoning survives. Keep "
        "qualifiers exactly ('about March to early June'). Write impersonally: never refer to the user (no 'I', 'my', 'the user', "
        "'he', 'she'); use passive or impersonal forms ('Desks must be moved to create space', 'Strangers cannot be "
        "approached cold', 'Low-commitment societies are preferred first'), labels for goals and decisions ('Goal: ...', "
        "'Decision: ...') and noun phrases for who the user is ('Second-year Computer Science undergraduate at UCL'). "
        "Other people by name; general knowledge as plain statements. Leave out pleasantries and talk "
        "about saving or about the conversation itself. There is no length limit.")),
    tags: list[str] = Field(default_factory=list, description="2-6 short topic tags, e.g. ['ucl', 'friendship']."),
    content: str | None = Field(None, description=(
        "Only if you cannot provide `topics`: a complete, detailed markdown record of the conversation instead.")),
    chat: str | None = Field(None, description=(
        "Which chat this came from, so the user can find it again: the chat's name as it appears in their chat list "
        "if you know it, otherwise a short recognisable description of the conversation; then the app. "
        "E.g. 'Brainstorming UCL societies · claude.ai' or 'OKF review UI fixes · Claude Code'.")),
) -> dict:
    """Save this conversation to the user's OKF knowledge base.

    Use this when the user asks to save, capture or remember the conversation (e.g. "save this", "save this
    conversation"). First call okf_vault_context, then call this once with the facts grouped by topic. You curate:
    mark each fact `review` true or false. Facts you mark false are added automatically; the rest (and every task or
    change to an existing fact) are reviewed by the user.
    Each project's document is built from these facts and their links (no rewriting), so be thorough and link the
    reasoning: detail or connections left out cannot be recovered.

    Keep this work out of the main chat when you can: if you can start a subagent that inherits this
    conversation (e.g. Claude Code's Agent tool with subagent_type "fork"), do not call these tools yourself.
    Delegate instead: ask the subagent to call okf_vault_context, then this tool once, and reply with only
    "Saved '<title>' (<capture_id>)". Never delegate to a fresh subagent that cannot see the conversation.
    If no such subagent is available, call the tools directly.
    """
    source = " ".join((chat or "").split())[:80] or "claude"
    if topics:
        return save_capture(title, _render(topics), tags, source=source, facts=_flatten(topics))
    return save_capture(title, content or "", tags, source=source)


if __name__ == "__main__":
    mcp.run()
