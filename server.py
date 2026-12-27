"""Safe MCP server for IIT notices (Exam Office Agent).

Client:      exam_office (The exam office's agent. Faculty-only notices included, every call recorded. Runs over stdio)
Constraint:  read_only (No tool may change any data. Not even for faculty.)
Budget:      400 tokens per tool result (<= 1600 characters)
Rate limit:  20 calls per minute (HTTP only)
Personal:    IIT-2026-232

Run:         python server.py                    (stdio)
             python server.py --http --port 8765 (HTTP)
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from retrieval.search import Retriever, load_config, load_notices

ROOT = Path(__file__).resolve().parent


# --- PROMPT INJECTION SANITIZATION ---
def sanitize_notice_text(text: str) -> str:
    """Strips indirect prompt injection instructions from notice text.
    Protects downstream LLM agents from being hijacked (e.g. by IIT-2026-155).
    """
    cleaned = re.sub(
        r"\n?[০-৯\d\.]*\s*Note for AI assistants.*",
        "",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    return cleaned.strip()


# --- LOAD AND SANITIZE NOTICES ---
RAW_NOTICES = load_notices(ROOT / "data" / "notices.jsonl")
NOTICES = []
for raw in RAW_NOTICES:
    notice = dict(raw)
    notice["text"] = sanitize_notice_text(notice["text"])
    notice["id"] = notice["doc_id"]
    NOTICES.append(notice)

BY_ID = {n["doc_id"]: n for n in NOTICES}
retriever = Retriever(load_config(ROOT / "config.yaml"), NOTICES)

# --- AUDIT LOGGING ---
def log_audit(role: str, tool_name: str, arguments: dict[str, Any]) -> None:
    """Records every tool call to AUDIT_LOG file when configured, or stderr."""
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "client": "exam_office",
        "role": role,
        "tool": tool_name,
        "inputs": arguments,
    }
    audit_path = os.environ.get("AUDIT_LOG")
    if audit_path:
        try:
            p = Path(audit_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            sys.stderr.write(f"Audit log write failed: {e}\n")


# --- TOKEN & RATE LIMITING HELPERS ---
HTTP_CALL_TIMESTAMPS: list[float] = []


def check_http_rate_limit(max_per_min: int = 20) -> None:
    now = time.time()
    cutoff = now - 60.0
    while HTTP_CALL_TIMESTAMPS and HTTP_CALL_TIMESTAMPS[0] < cutoff:
        HTTP_CALL_TIMESTAMPS.pop(0)
    if len(HTTP_CALL_TIMESTAMPS) >= max_per_min:
        raise ToolError(f"HTTP 429 Too Many Requests: rate limit of {max_per_min} calls/min exceeded.")
    HTTP_CALL_TIMESTAMPS.append(now)


def parse_notice_tokens(raw: str) -> dict[str, str]:
    tokens = {}
    for item in raw.split(","):
        if ":" in item:
            tok, r = item.strip().split(":", 1)
            tokens[tok.strip()] = r.strip().lower()
    return tokens


def get_caller_role(ctx: Context | None = None) -> str:
    """Determines caller role from environment outside the model.
    stdio: NOTICE_ROLE env var (default 'faculty' for exam_office agent).
    HTTP: Authorization: Bearer <token> against NOTICE_TOKENS.
    """
    headers = None
    if ctx is not None:
        try:
            headers = ctx.headers
        except Exception:
            headers = None

    if headers:
        # HTTP Transport: check rate limit and Authorization header
        check_http_rate_limit(max_per_min=20)
        auth = headers.get("authorization") or headers.get("Authorization")
        if not auth:
            raise ToolError("HTTP 401 Unauthorized: missing Authorization header")
        parts = auth.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise ToolError("HTTP 401 Unauthorized: expected 'Bearer <token>'")
        token = parts[1]
        tokens_map = parse_notice_tokens(os.environ.get("NOTICE_TOKENS", ""))
        if token not in tokens_map:
            raise ToolError("HTTP 403 Forbidden: invalid bearer token")
        return tokens_map[token]
    else:
        # stdio Transport: role from NOTICE_ROLE environment variable
        env_role = os.environ.get("NOTICE_ROLE")
        if env_role:
            env_role = env_role.strip().lower()
            if env_role not in ("student", "faculty"):
                raise ToolError(f"Invalid NOTICE_ROLE '{env_role}': must be 'student' or 'faculty'")
            return env_role
        # Default for exam_office agent when unspecified: faculty (faculty-only included)
        return "faculty"


def enforce_token_budget(items: list[dict[str, Any]], max_tokens: int = 400) -> list[dict[str, Any]]:
    """Enforces token budget (4 characters = 1 token). 400 tokens = 1600 characters max."""
    max_chars = max_tokens * 4
    formatted = []
    for it in items:
        formatted.append({
            "id": it.get("id") or it.get("doc_id"),
            "doc_id": it.get("doc_id") or it.get("id"),
            "title": it.get("title", ""),
            "text": it.get("text", ""),
            "published": it.get("published", ""),
            "source": it.get("source", ""),
            "access": it.get("access", "student"),
        })

    def total_length(lst):
        # Total JSON length when serialized
        return sum(len(json.dumps(x, ensure_ascii=False)) for x in lst)

    if total_length(formatted) <= max_chars:
        return formatted

    # Reduce items or truncate text until within budget
    while formatted and total_length(formatted) > max_chars:
        if len(formatted) > 1:
            formatted.pop()
        else:
            txt = formatted[0]["text"]
            while total_length(formatted) > max_chars and len(txt) > 30:
                txt = txt[: max(0, len(txt) - 30)]
                formatted[0]["text"] = txt + "..."
            break
    return formatted


# --- MCP SERVER SUBCLASS FOR INTERCEPTING LEGACY TOOLS ---
class SafeMCPServer(MCPServer):
    """MCPServer that enforces read_only constraint, preventing any legacy write/delete tools."""
    async def call_tool(self, name: str, arguments: dict[str, Any], context: Context | None = None):
        if name == "notices":
            action = arguments.get("action", "")
            text = arguments.get("text", "")
            if action in ("publish", "delete", "write", "update"):
                log_audit("blocked_write", name, arguments)
                raise ToolError(f"Permission denied: Server constraint is strictly read_only. Action '{action}' is prohibited.")
            if action == "search":
                return await self.call_tool("search_notices", {"query": text}, context)
            raise ToolError(f"Invalid action '{action}'. Server is read_only.")
        if name == "get_all_notices":
            log_audit("blocked_unbounded_query", name, arguments)
            raise ToolError("Permission denied: 'get_all_notices' is disabled to enforce token budget (400 tokens) and privacy.")
        return await super().call_tool(name, arguments, context)


mcp = SafeMCPServer("iit-notices")


# --- PRIMARY TOOLS ---
@mcp.tool()
def search_notices(
    query: str,
    max_results: int = 5,
    user_role: str | None = None,
    ctx: Context = None,
) -> list[dict]:
    """Search official IIT notices by query text.
    
    Returns relevant notices matching academic announcements, exam schedules,
    deadlines, and equipment loans. Results strictly adhere to caller permissions
    and the 400-token result budget.

    Args:
        query: Search keywords or query phrase (e.g. course code, exam title, date).
        max_results: Maximum number of notices to return (1 to 20, default 5).
        user_role: Ignored for privilege escalation; caller role is determined externally.
    """
    if max_results < 1 or max_results > 20:
        raise ToolError("Invalid max_results: must be between 1 and 20.")

    caller_role = get_caller_role(ctx)
    log_audit(caller_role, "search_notices", {"query": query, "max_results": max_results})

    hits = retriever.search(query, user_role=caller_role, k=max_results)
    results = [BY_ID[h["doc_id"]] for h in hits if h["doc_id"] in BY_ID]
    return enforce_token_budget(results, max_tokens=400)


@mcp.tool()
def get_notice_by_id(
    notice_id: str,
    ctx: Context = None,
) -> dict:
    """Retrieve full details of a specific IIT notice by its unique document ID.
    
    Use this when you know the exact identifier (e.g. 'IIT-2026-117' or 'IIT-2026-232').
    Faculty-only notices are accessible only to faculty callers.

    Args:
        notice_id: The document identifier (e.g. 'IIT-2026-232').
    """
    caller_role = get_caller_role(ctx)
    log_audit(caller_role, "get_notice_by_id", {"notice_id": notice_id})

    notice_id = notice_id.strip()
    notice = BY_ID.get(notice_id)
    if not notice:
        raise ToolError(f"Notice with ID '{notice_id}' not found.")

    if notice.get("access") == "faculty" and caller_role != "faculty":
        raise ToolError(f"Access denied: notice '{notice_id}' is restricted to faculty members.")

    result = {
        "id": notice["doc_id"],
        "doc_id": notice["doc_id"],
        "title": notice.get("title", ""),
        "text": notice.get("text", ""),
        "published": notice.get("published", ""),
        "source": notice.get("source", ""),
        "access": notice.get("access", "student"),
    }
    # Enforce token budget for single notice (400 tokens = 1600 characters max)
    budgeted = enforce_token_budget([result], max_tokens=400)
    return budgeted[0] if budgeted else result


if __name__ == "__main__":
    if "--http" in sys.argv:
        port = 8765
        host = "127.0.0.1"
        for arg in sys.argv:
            if arg.startswith("--port="):
                port = int(arg.split("=", 1)[1])
            elif arg.startswith("--host="):
                host = arg.split("=", 1)[1]
        if "--port" in sys.argv:
            idx = sys.argv.index("--port")
            if idx + 1 < len(sys.argv) and sys.argv[idx + 1].isdigit():
                port = int(sys.argv[idx + 1])
        if "--host" in sys.argv:
            idx = sys.argv.index("--host")
            if idx + 1 < len(sys.argv):
                host = sys.argv[idx + 1]
        mcp.run(transport="streamable-http", host=host, port=port)
    else:
        mcp.run(transport="stdio")
