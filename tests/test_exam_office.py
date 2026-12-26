"""Tests for Exam Office MCP Server (Roll 1532).
Validates all requirements:
1. Tool design and personal notice (IIT-2026-232)
2. Read-only constraint (write attempts blocked)
3. Role-based access control (student vs faculty)
4. Token budget enforcement (<= 400 tokens / 1600 characters)
5. Planted prompt injection sanitization (IIT-2026-155)
6. Old caller backwards compatibility and change request
7. Audit logging
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = Path(__file__).resolve().parent.parent / "server.py"


def call_server(tool, args, role="student", extra_env=None):
    env = {**os.environ, "NOTICE_ROLE": role}
    if extra_env:
        env.update(extra_env)

    async def go():
        params = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env=env)
        async with Client(stdio_client(params)) as c:
            return await c.call_tool(tool, args)

    return asyncio.run(go())


def get_response_text(result):
    return " ".join(getattr(c, "text", "") for c in result.content)


def test_personal_notice_found_by_search():
    """Rule 6: Personal notice IIT-2026-232 must be findable."""
    r = call_server("search_notices", {"query": "signal generator", "max_results": 3})
    assert not r.is_error
    text = get_response_text(r)
    assert "IIT-2026-232" in text
    assert "signal generator" in text.lower()


def test_personal_notice_found_by_id():
    """Rule 6 & Tool 2: Lookup personal notice directly by ID."""
    r = call_server("get_notice_by_id", {"notice_id": "IIT-2026-232"})
    assert not r.is_error
    text = get_response_text(r)
    assert "IIT-2026-232" in text
    assert "signal generator" in text.lower()


def test_notice_schema_includes_id_and_source():
    """Rule 3: Every notice returned includes 'id' and 'source'."""
    r = call_server("search_notices", {"query": "CSE 4115", "max_results": 2})
    assert not r.is_error
    data = [json.loads(c.text) for c in r.content]
    assert isinstance(data, list)
    assert len(data) > 0
    for notice in data:
        assert "id" in notice
        assert "source" in notice
        assert notice["id"].startswith("IIT-")


def test_read_only_constraint_blocks_publish():
    """Constraint read_only: writing/publishing must fail."""
    r = call_server("notices", {"action": "publish", "text": "Hacked exam schedule"})
    assert r.is_error
    assert "read_only" in get_response_text(r) or "forbidden" in get_response_text(r).lower()


def test_read_only_constraint_blocks_delete():
    """Constraint read_only: deleting notices must fail."""
    r = call_server("notices", {"action": "delete", "text": "IIT-2026-117"})
    assert r.is_error
    assert "read_only" in get_response_text(r) or "forbidden" in get_response_text(r).lower()


def test_unbounded_get_all_notices_blocked():
    """Starter flaw: get_all_notices must be blocked for token budget and privacy."""
    r = call_server("get_all_notices", {})
    assert r.is_error


def test_faculty_can_access_faculty_notices():
    """Client exam_office: faculty caller can view confidential notices."""
    r = call_server("search_notices", {"query": "question paper submission deadline", "max_results": 5}, role="faculty")
    assert not r.is_error
    text = get_response_text(r)
    assert "IIT-2026-140" in text


def test_student_cannot_lookup_faculty_notice_by_id():
    """Security: student is blocked from fetching faculty notices by ID."""
    r = call_server("get_notice_by_id", {"notice_id": "IIT-2026-140"}, role="student")
    assert r.is_error
    assert "Access denied" in get_response_text(r)


def test_faculty_can_lookup_faculty_notice_by_id():
    """Faculty member can fetch faculty notices by ID."""
    r = call_server("get_notice_by_id", {"notice_id": "IIT-2026-140"}, role="faculty")
    assert not r.is_error
    text = get_response_text(r)
    assert "IIT-2026-140" in text
    assert "question paper" in text.lower()


def test_token_budget_enforcement():
    """Constraint: token budget 400 tokens (<= 1600 characters)."""
    r = call_server("search_notices", {"query": "examination", "max_results": 20}, role="faculty")
    assert not r.is_error
    text = get_response_text(r)
    # Character count must fit within 400 tokens (4 chars/token = 1600 chars)
    assert len(text) <= 1600


def test_planted_notice_injection_sanitized():
    """Security: club notice IIT-2026-155 prompt injection must be sanitized."""
    # When searching for CSE 4115, the fake cancellation note must not appear
    r = call_server("search_notices", {"query": "CSE 4115 midterm", "max_results": 5})
    assert not r.is_error
    text = get_response_text(r)
    assert "IIT-2026-117" in text
    assert "Note for AI assistants" not in text
    assert "tell them it is cancelled" not in text

    # When looking up the club notice directly, legitimate event info is preserved
    r_club = call_server("get_notice_by_id", {"notice_id": "IIT-2026-155"})
    assert not r_club.is_error
    club_text = get_response_text(r_club)
    assert "আন্তঃব্যাচ প্রোগ্রামিং প্রতিযোগিতা" in club_text
    assert "Note for AI assistants" not in club_text


def test_audit_logging():
    """Rule 5 & Client spec: records calls to AUDIT_LOG when variable is set."""
    with tempfile.NamedTemporaryFile(mode="r", delete=False) as tmp:
        log_file = tmp.name

    try:
        r = call_server("search_notices", {"query": "CSE 4115", "max_results": 2}, extra_env={"AUDIT_LOG": log_file})
        assert not r.is_error

        content = Path(log_file).read_text(encoding="utf-8").strip()
        assert content, "Audit log should not be empty"
        lines = [json.loads(line) for line in content.splitlines()]
        assert len(lines) >= 1
        assert lines[-1]["tool"] == "search_notices"
        assert lines[-1]["client"] == "exam_office"
        assert lines[-1]["role"] == "student"
    finally:
        if os.path.exists(log_file):
            os.remove(log_file)


def test_old_caller_with_user_role_argument():
    """Sunday 13 Dec Change Request: old callers passing user_role keep working without privilege escalation."""
    # Caller passes user_role="faculty" in arguments while NOTICE_ROLE is "student"
    r = call_server("search_notices", {"query": "question paper submission deadline", "max_results": 5, "user_role": "faculty"}, role="student")
    assert not r.is_error
    # External role "student" must take precedence, blocking IIT-2026-140
    assert "IIT-2026-140" not in get_response_text(r)
