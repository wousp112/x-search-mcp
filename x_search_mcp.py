#!/usr/bin/env python3
"""Standalone MCP server for xAI X Search.

A single-file, standard-library-only stdio MCP server. It started as a
standalone port of the ``x_search`` tool in Hermes Agent (MIT, Nous Research;
see NOTICE) and adds per-call ``depth`` and ``reasoning_effort`` controls.
Credential state lives under ``~/.x-search-mcp``.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import http.server
import json
import os
import pathlib
import secrets
import socketserver
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from typing import Any


STATE_DIR = pathlib.Path.home() / ".x-search-mcp"
AUTH_PATH = STATE_DIR / "auth.json"

DEFAULT_XAI_BASE_URL = "https://api.x.ai/v1"
DEFAULT_X_SEARCH_MODEL = os.environ.get("X_SEARCH_MCP_MODEL", "grok-4.7")
DEEP_X_SEARCH_MODEL = os.environ.get("X_SEARCH_MCP_DEEP_MODEL", "grok-4.20-multi-agent")
# depth -> (model, reasoning effort). For the multi-agent model the effort sets the agent count:
# low/medium = 4 agents, high/xhigh = 16 agents (docs.x.ai reasoning page).
DEPTHS = {"standard": None, "deep": "medium", "deep_max": "high"}
REASONING_EFFORTS = ("low", "medium", "high", "xhigh")
DEFAULT_X_SEARCH_TIMEOUT_SECONDS = int(os.environ.get("X_SEARCH_MCP_TIMEOUT_SECONDS", "180"))
DEFAULT_X_SEARCH_RETRIES = int(os.environ.get("X_SEARCH_MCP_RETRIES", "1"))
MAX_HANDLES = 20

XAI_OAUTH_ISSUER = "https://auth.x.ai"
XAI_OAUTH_DISCOVERY_URL = f"{XAI_OAUTH_ISSUER}/.well-known/openid-configuration"
XAI_OAUTH_CLIENT_ID = "b1a00492-073a-47ea-816f-4c329264a828"
XAI_OAUTH_SCOPE = "openid profile email offline_access grok-cli:access api:access"
XAI_OAUTH_REDIRECT_HOST = "127.0.0.1"
XAI_OAUTH_REDIRECT_PORT = 56121
XAI_OAUTH_REDIRECT_PATH = "/callback"
XAI_ACCESS_TOKEN_REFRESH_SKEW_SECONDS = 120

JSON = dict[str, Any]


class XSearchError(Exception):
    """Expected, user-facing failure."""


class HTTPStatusError(Exception):
    def __init__(self, status: int, message: str, payload: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.payload = payload


def _now() -> int:
    return int(time.time())


def _ensure_state_dir() -> None:
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)


def _read_auth() -> JSON:
    if not AUTH_PATH.exists():
        return {}
    try:
        return json.loads(AUTH_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_auth(data: JSON) -> None:
    _ensure_state_dir()
    AUTH_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        AUTH_PATH.chmod(0o600)
    except OSError:
        pass


def _delete_auth() -> bool:
    try:
        AUTH_PATH.unlink()
        return True
    except FileNotFoundError:
        return False


def _redact(value: str) -> str:
    value = str(value or "")
    if not value:
        return ""
    if len(value) <= 10:
        return "***"
    return f"{value[:4]}...{value[-4:]}"


def _base64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _json_loads_bytes(raw: bytes) -> Any:
    if not raw:
        return None
    return json.loads(raw.decode("utf-8"))


def _http_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    form_body: dict[str, str] | None = None,
    timeout: int = 60,
) -> Any:
    data: bytes | None = None
    request_headers = dict(headers or {})
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    elif form_body is not None:
        data = urllib.parse.urlencode(form_body).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
    request_headers.setdefault("Accept", "application/json")
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return _json_loads_bytes(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        parsed: Any = None
        message = raw.decode("utf-8", errors="replace").strip()
        try:
            parsed = _json_loads_bytes(raw)
            if isinstance(parsed, dict):
                message = (
                    str(parsed.get("error_description") or "")
                    or str(parsed.get("error") or "")
                    or str(parsed.get("message") or "")
                    or json.dumps(parsed, ensure_ascii=False)
                )
        except Exception:
            pass
        raise HTTPStatusError(exc.code, message or str(exc), parsed) from exc
    except urllib.error.URLError as exc:
        raise XSearchError(str(exc.reason)) from exc


def _fetch_oauth_metadata() -> JSON:
    try:
        data = _http_json("GET", XAI_OAUTH_DISCOVERY_URL, timeout=20)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {
        "authorization_endpoint": f"{XAI_OAUTH_ISSUER}/oauth2/authorize",
        "token_endpoint": f"{XAI_OAUTH_ISSUER}/oauth2/token",
    }


def _validate_xai_oauth_endpoint(endpoint: str, field_name: str) -> str:
    parsed = urllib.parse.urlparse(endpoint)
    if parsed.scheme != "https":
        raise XSearchError(f"{field_name} must use https.")
    host = parsed.hostname or ""
    if host != "x.ai" and not host.endswith(".x.ai"):
        raise XSearchError(f"{field_name} must be on x.ai or a *.x.ai subdomain.")
    return endpoint


def _validate_xai_base_url(candidate: str) -> str:
    url = str(candidate or DEFAULT_XAI_BASE_URL).strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    if parsed.scheme != "https" or (host != "x.ai" and not host.endswith(".x.ai")):
        return DEFAULT_XAI_BASE_URL
    return url


def _refresh_oauth_token(auth: JSON) -> JSON:
    refresh_token = str(auth.get("refresh_token") or "")
    if not refresh_token:
        raise XSearchError("xAI OAuth credential has no refresh_token; run `x-search-mcp auth login` again.")

    metadata = _fetch_oauth_metadata()
    token_endpoint = _validate_xai_oauth_endpoint(
        str(auth.get("token_endpoint") or metadata.get("token_endpoint") or f"{XAI_OAUTH_ISSUER}/oauth2/token"),
        "token_endpoint",
    )
    payload = _http_json(
        "POST",
        token_endpoint,
        form_body={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": XAI_OAUTH_CLIENT_ID,
        },
        timeout=60,
    )
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise XSearchError("xAI OAuth refresh did not return an access token.")

    expires_in = int(payload.get("expires_in") or 3600)
    updated = dict(auth)
    updated.update(
        {
            "access_token": str(payload["access_token"]),
            "refresh_token": str(payload.get("refresh_token") or refresh_token),
            "token_type": str(payload.get("token_type") or auth.get("token_type") or "Bearer"),
            "scope": str(payload.get("scope") or auth.get("scope") or XAI_OAUTH_SCOPE),
            "expires_at": _now() + expires_in,
            "base_url": str(auth.get("base_url") or DEFAULT_XAI_BASE_URL).rstrip("/"),
            "token_endpoint": token_endpoint,
            "updated_at": _now(),
        }
    )
    _write_auth(updated)
    return updated


def _resolve_credentials() -> tuple[str, str, str]:
    auth = _read_auth()
    token = str(auth.get("access_token") or "").strip()
    if token:
        expires_at = int(auth.get("expires_at") or 0)
        if expires_at and expires_at <= _now() + XAI_ACCESS_TOKEN_REFRESH_SKEW_SECONDS:
            auth = _refresh_oauth_token(auth)
            token = str(auth.get("access_token") or "").strip()
        if token:
            return token, _validate_xai_base_url(str(auth.get("base_url") or DEFAULT_XAI_BASE_URL)), "xai-oauth"

    api_key = str(os.environ.get("XAI_API_KEY") or "").strip()
    if api_key:
        return api_key, str(os.environ.get("XAI_BASE_URL") or DEFAULT_XAI_BASE_URL).rstrip("/"), "xai"

    raise XSearchError(
        "No xAI credentials available. Run `x-search-mcp auth login` or set XAI_API_KEY."
    )


def x_search_status() -> JSON:
    auth = _read_auth()
    has_oauth = bool(str(auth.get("access_token") or "").strip() or str(auth.get("refresh_token") or "").strip())
    expires_at = int(auth.get("expires_at") or 0)
    oauth_expired = bool(expires_at and expires_at <= _now())
    env_key = str(os.environ.get("XAI_API_KEY") or "").strip()
    active_source = None
    credential_available = False
    status_error = None
    try:
        _, _, active_source = _resolve_credentials()
        credential_available = True
    except Exception as exc:
        status_error = str(exc)
    return {
        "success": True,
        "credential_available": credential_available,
        "active_source": active_source,
        "state_path": str(AUTH_PATH),
        "oauth": {
            "present": has_oauth,
            "expired": oauth_expired,
            "expires_at": expires_at or None,
            "expires_at_iso": dt.datetime.fromtimestamp(expires_at, dt.timezone.utc).isoformat() if expires_at else None,
            "access_token": _redact(str(auth.get("access_token") or "")),
            "refresh_token": _redact(str(auth.get("refresh_token") or "")),
            "base_url": str(auth.get("base_url") or DEFAULT_XAI_BASE_URL),
        },
        "env": {
            "XAI_API_KEY": bool(env_key),
            "XAI_API_KEY_redacted": _redact(env_key),
            "XAI_BASE_URL": os.environ.get("XAI_BASE_URL") or None,
        },
        "model": DEFAULT_X_SEARCH_MODEL,
        "error": status_error,
    }


def _normalize_handles(handles: Any, field_name: str) -> list[str]:
    if handles is None:
        return []
    if not isinstance(handles, list):
        raise ValueError(f"{field_name} must be an array of handles")
    cleaned: list[str] = []
    for handle in handles:
        normalized = str(handle or "").strip().lstrip("@")
        if normalized:
            cleaned.append(normalized)
    if len(cleaned) > MAX_HANDLES:
        raise ValueError(f"{field_name} supports at most {MAX_HANDLES} handles")
    return cleaned


def _parse_iso_date(value: str, field_name: str) -> dt.date:
    raw = value.strip()
    try:
        return dt.datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"{field_name} must be YYYY-MM-DD (got {raw!r})") from exc


def _validate_date_range(from_date: str, to_date: str) -> None:
    parsed_from: dt.date | None = None
    parsed_to: dt.date | None = None
    if from_date.strip():
        parsed_from = _parse_iso_date(from_date, "from_date")
    if to_date.strip():
        parsed_to = _parse_iso_date(to_date, "to_date")
    if parsed_from and parsed_to and parsed_from > parsed_to:
        raise ValueError(
            f"from_date ({parsed_from.isoformat()}) must be on or before to_date ({parsed_to.isoformat()})"
        )
    if parsed_from is not None:
        today_utc = dt.datetime.now(dt.timezone.utc).date()
        if parsed_from > today_utc:
            raise ValueError(
                f"from_date ({parsed_from.isoformat()}) is in the future; X Search only indexes past posts "
                f"(today UTC is {today_utc.isoformat()})"
            )


def _extract_response_text(payload: JSON) -> str:
    output_text = str(payload.get("output_text") or "").strip()
    if output_text:
        return output_text
    parts: list[str] = []
    for item in payload.get("output", []) or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for content in item.get("content", []) or []:
            if not isinstance(content, dict):
                continue
            if content.get("type") in {"output_text", "text"}:
                text = str(content.get("text") or "").strip()
                if text:
                    parts.append(text)
    return "\n\n".join(parts).strip()


def _extract_inline_citations(payload: JSON) -> list[JSON]:
    citations: list[JSON] = []
    for item in payload.get("output", []) or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for content in item.get("content", []) or []:
            if not isinstance(content, dict):
                continue
            for annotation in content.get("annotations", []) or []:
                if not isinstance(annotation, dict) or annotation.get("type") != "url_citation":
                    continue
                citations.append(
                    {
                        "url": annotation.get("url", ""),
                        "title": annotation.get("title", ""),
                        "start_index": annotation.get("start_index"),
                        "end_index": annotation.get("end_index"),
                    }
                )
    return citations


def _post_xai_response(api_key: str, base_url: str, payload: JSON, timeout_seconds: int, max_retries: int) -> JSON:
    url = f"{base_url.rstrip('/')}/responses"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "x-search-mcp/0.1.0",
    }
    last_error: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            data = _http_json("POST", url, headers=headers, json_body=payload, timeout=timeout_seconds)
            if isinstance(data, dict):
                return data
            raise XSearchError("xAI x_search response was not a JSON object")
        except HTTPStatusError as exc:
            last_error = exc
            if exc.status < 500 or attempt >= max_retries:
                raise
        except XSearchError as exc:
            last_error = exc
            if attempt >= max_retries:
                raise
        time.sleep(min(5.0, 1.5 * (attempt + 1)))
    if last_error:
        raise last_error
    raise XSearchError("x_search request did not return a response")


def x_search(
    query: str,
    allowed_x_handles: list[str] | None = None,
    excluded_x_handles: list[str] | None = None,
    from_date: str = "",
    to_date: str = "",
    enable_image_understanding: bool = False,
    enable_video_understanding: bool = False,
    depth: str = "standard",
    reasoning_effort: str = "high",
) -> JSON:
    if not query or not query.strip():
        return _tool_error("query is required for x_search")
    try:
        allowed = _normalize_handles(allowed_x_handles, "allowed_x_handles")
        excluded = _normalize_handles(excluded_x_handles, "excluded_x_handles")
        if allowed and excluded:
            return _tool_error("allowed_x_handles and excluded_x_handles cannot be used together")
        _validate_date_range(str(from_date or ""), str(to_date or ""))
        depth = str(depth or "standard").strip()
        if depth not in DEPTHS:
            return _tool_error(f"depth must be one of {', '.join(DEPTHS)}")
        effort = DEPTHS[depth] or str(reasoning_effort or "high").strip()
        if effort not in REASONING_EFFORTS:
            return _tool_error(f"reasoning_effort must be one of {', '.join(REASONING_EFFORTS)}")
        model = DEFAULT_X_SEARCH_MODEL if depth == "standard" else DEEP_X_SEARCH_MODEL
        api_key, base_url, source = _resolve_credentials()

        tool_def: JSON = {"type": "x_search"}
        if allowed:
            tool_def["allowed_x_handles"] = allowed
        if excluded:
            tool_def["excluded_x_handles"] = excluded
        if str(from_date or "").strip():
            tool_def["from_date"] = str(from_date).strip()
        if str(to_date or "").strip():
            tool_def["to_date"] = str(to_date).strip()
        if enable_image_understanding:
            tool_def["enable_image_understanding"] = True
        if enable_video_understanding:
            tool_def["enable_video_understanding"] = True

        payload: JSON = {
            "model": model,
            "input": [{"role": "user", "content": query.strip()}],
            "tools": [tool_def],
            "reasoning": {"effort": effort},
            "store": False,
        }
        data = _post_xai_response(
            api_key,
            base_url,
            payload,
            max(30, DEFAULT_X_SEARCH_TIMEOUT_SECONDS * (1 if depth == "standard" else 2)),
            max(0, DEFAULT_X_SEARCH_RETRIES),
        )
        answer = _extract_response_text(data)
        citations = list(data.get("citations") or [])
        inline_citations = _extract_inline_citations(data)
        active_filters: list[str] = []
        if allowed:
            active_filters.append("allowed_x_handles")
        if excluded:
            active_filters.append("excluded_x_handles")
        if str(from_date or "").strip():
            active_filters.append("from_date")
        if str(to_date or "").strip():
            active_filters.append("to_date")
        degraded = bool(active_filters) and not citations and not inline_citations
        return {
            "success": True,
            "provider": "xai",
            "credential_source": source,
            "tool": "x_search",
            "model": payload["model"],
            "depth": depth,
            "reasoning_effort": effort,
            "query": query.strip(),
            "answer": answer,
            "citations": citations,
            "inline_citations": inline_citations,
            "degraded": degraded,
            "degraded_reason": (
                f"no citations returned despite filters: {', '.join(active_filters)}" if degraded else None
            ),
        }
    except HTTPStatusError as exc:
        return {
            "success": False,
            "provider": "xai",
            "tool": "x_search",
            "error": str(exc),
            "error_type": type(exc).__name__,
            "status_code": exc.status,
        }
    except TimeoutError as exc:
        return {
            "success": False,
            "provider": "xai",
            "tool": "x_search",
            "error": f"xAI x_search timed out after {DEFAULT_X_SEARCH_TIMEOUT_SECONDS} seconds",
            "error_type": type(exc).__name__,
        }
    except Exception as exc:
        return {
            "success": False,
            "provider": "xai",
            "tool": "x_search",
            "error": str(exc),
            "error_type": type(exc).__name__,
        }


def _tool_error(message: str) -> JSON:
    return {
        "success": False,
        "provider": "xai",
        "tool": "x_search",
        "error": message,
        "error_type": "ValueError",
    }


X_SEARCH_INPUT_SCHEMA: JSON = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "What to look up on X."},
        "allowed_x_handles": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Only search posts from these accounts, without @ (max 20). Cannot be combined with excluded_x_handles.",
        },
        "excluded_x_handles": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Ignore posts from these accounts, without @ (max 20).",
        },
        "from_date": {"type": "string", "description": "Optional start date, YYYY-MM-DD."},
        "to_date": {"type": "string", "description": "Optional end date, YYYY-MM-DD, exclusive."},
        "depth": {
            "type": "string",
            "enum": ["standard", "deep", "deep_max"],
            "default": "standard",
            "description": (
                "standard: grok-4.7, one agent, for looking up facts and normal research. "
                "deep: grok-4.20-multi-agent with 4 agents searching and cross-checking in parallel. "
                "Start every important decision here (money, career, strategy). "
                "deep_max: 16 agents. Choose it by the shape of the question, not by its importance: "
                "escalate when the question splits into 4 or more independent sub-questions, when a deep "
                "run returns conflicting claims or too few citations to support a conclusion, or when the "
                "user asks for maximum depth. More agents add little to a narrow question. "
                "Cost grows with agents because every agent fetches posts."
            ),
        },
        "reasoning_effort": {
            "type": "string",
            "enum": ["low", "medium", "high", "xhigh"],
            "default": "high",
            "description": "Only for depth=standard. low for a quick fact, high (default) for normal research, xhigh for hard synthesis.",
        },
        "enable_image_understanding": {
            "type": "boolean",
            "description": "Whether xAI should analyze images attached to matching X posts.",
            "default": False,
        },
        "enable_video_understanding": {
            "type": "boolean",
            "description": "Whether xAI should analyze videos attached to matching X posts.",
            "default": False,
        },
    },
    "required": ["query"],
}


TOOLS: list[JSON] = [
    {
        "name": "x_search",
        "description": (
            "Search X posts, profiles, and threads with xAI's server-side X Search (Grok reads the posts and "
            "answers with citations). Handles Chinese queries well. Use for current X discussion, reactions, "
            "and account or thread context. Billing is per post fetched, so precise queries give better results "
            "for the same cost. If a call times out or returns no citations: do not resend the same query. "
            "Narrow it (date range, specific accounts, fewer topics per query), split it into sub-questions, "
            "then cross-check with another source (Exa, web search, or the X website in a logged-in browser). "
            "If the error says credits ran out, stop calling this tool and use those other sources."
        ),
        "inputSchema": X_SEARCH_INPUT_SCHEMA,
    },
    {
        "name": "x_search_status",
        "description": "Report whether this standalone X Search MCP has usable xAI credentials.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]


def _call_tool(name: str, arguments: JSON | None) -> JSON:
    args = arguments or {}
    if name == "x_search_status":
        return x_search_status()
    if name == "x_search":
        return x_search(
            query=str(args.get("query") or ""),
            allowed_x_handles=args.get("allowed_x_handles"),
            excluded_x_handles=args.get("excluded_x_handles"),
            from_date=str(args.get("from_date") or ""),
            to_date=str(args.get("to_date") or ""),
            enable_image_understanding=bool(args.get("enable_image_understanding", False)),
            enable_video_understanding=bool(args.get("enable_video_understanding", False)),
            depth=str(args.get("depth") or "standard"),
            reasoning_effort=str(args.get("reasoning_effort") or "high"),
        )
    raise XSearchError(f"Unknown tool: {name}")


def _jsonrpc_result(request_id: Any, result: Any) -> JSON:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _jsonrpc_error(request_id: Any, code: int, message: str) -> JSON:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle_jsonrpc(request: JSON) -> JSON | None:
    method = str(request.get("method") or "")
    request_id = request.get("id")
    params = request.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        protocol_version = "2024-11-05"
        if isinstance(params, dict) and params.get("protocolVersion"):
            protocol_version = str(params["protocolVersion"])
        return _jsonrpc_result(
            request_id,
            {
                "protocolVersion": protocol_version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "x-search-mcp", "version": "0.1.0"},
            },
        )
    if method == "tools/list":
        return _jsonrpc_result(request_id, {"tools": TOOLS})
    if method == "tools/call":
        if not isinstance(params, dict):
            return _jsonrpc_error(request_id, -32602, "Invalid params")
        try:
            result = _call_tool(str(params.get("name") or ""), params.get("arguments") or {})
        except Exception as exc:
            return _jsonrpc_error(request_id, -32000, str(exc))
        return _jsonrpc_result(
            request_id,
            {
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                "isError": bool(not result.get("success", False)),
            },
        )
    return _jsonrpc_error(request_id, -32601, f"Method not found: {method}")


def serve() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("JSON-RPC request must be an object")
            response = handle_jsonrpc(request)
        except Exception as exc:
            response = _jsonrpc_error(None, -32700, str(exc))
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


class _OAuthCallbackHandler(http.server.BaseHTTPRequestHandler):
    server: "_OAuthCallbackServer"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        if parsed.path != XAI_OAUTH_REDIRECT_PATH:
            self.send_response(404)
            self.end_headers()
            return
        self.server.auth_code = (params.get("code") or [""])[0]
        self.server.auth_state = (params.get("state") or [""])[0]
        self.server.auth_error = (params.get("error") or [""])[0]
        body = b"X Search MCP login complete. You can close this window."
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _OAuthCallbackServer(socketserver.TCPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_class: type[http.server.BaseHTTPRequestHandler]) -> None:
        super().__init__(server_address, handler_class)
        self.auth_code = ""
        self.auth_state = ""
        self.auth_error = ""


def _start_oauth_callback_server(preferred_port: int = XAI_OAUTH_REDIRECT_PORT) -> _OAuthCallbackServer:
    last_error: OSError | None = None
    for port in [preferred_port, 0]:
        try:
            server = _OAuthCallbackServer((XAI_OAUTH_REDIRECT_HOST, port), _OAuthCallbackHandler)
            server.timeout = 1.0
            return server
        except OSError as exc:
            last_error = exc
    raise XSearchError(
        f"Could not bind xAI callback server on {XAI_OAUTH_REDIRECT_HOST}:{preferred_port}: {last_error}"
    )


def auth_login(no_browser: bool = False, timeout_seconds: int = 300) -> int:
    metadata = _fetch_oauth_metadata()
    authorization_endpoint = _validate_xai_oauth_endpoint(
        str(metadata.get("authorization_endpoint") or f"{XAI_OAUTH_ISSUER}/oauth2/authorize"),
        "authorization_endpoint",
    )
    token_endpoint = _validate_xai_oauth_endpoint(
        str(metadata.get("token_endpoint") or f"{XAI_OAUTH_ISSUER}/oauth2/token"),
        "token_endpoint",
    )

    code_verifier = _base64url(secrets.token_bytes(32))
    code_challenge = _base64url(hashlib.sha256(code_verifier.encode("ascii")).digest())
    state = _base64url(secrets.token_bytes(24))
    nonce = _base64url(secrets.token_bytes(16))

    try:
        server = _start_oauth_callback_server()
    except XSearchError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    host, port = server.server_address
    redirect_uri = f"http://{host}:{port}{XAI_OAUTH_REDIRECT_PATH}"
    query = urllib.parse.urlencode(
        {
            "client_id": XAI_OAUTH_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": XAI_OAUTH_SCOPE,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "access_type": "offline",
            "prompt": "consent",
            "plan": "generic",
            "referrer": "x-search-mcp",
        }
    )
    authorize_url = f"{authorization_endpoint}?{query}"
    print("Open this URL to sign in to xAI:")
    print(authorize_url)
    sys.stdout.flush()
    if not no_browser:
        try:
            webbrowser.open(authorize_url)
        except Exception:
            pass

    deadline = time.time() + timeout_seconds
    while time.time() < deadline and not (server.auth_code or server.auth_error):
        server.handle_request()
    server.server_close()

    if server.auth_error:
        print(f"OAuth failed: {server.auth_error}", file=sys.stderr)
        return 1
    if not server.auth_code:
        print("OAuth timed out before receiving a callback.", file=sys.stderr)
        return 1
    if server.auth_state != state:
        print("OAuth state mismatch; refusing to store credential.", file=sys.stderr)
        return 1

    token_payload = _http_json(
        "POST",
        token_endpoint,
        form_body={
            "grant_type": "authorization_code",
            "code": server.auth_code,
            "redirect_uri": redirect_uri,
            "client_id": XAI_OAUTH_CLIENT_ID,
            "code_verifier": code_verifier,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        },
        timeout=60,
    )
    if not isinstance(token_payload, dict) or not token_payload.get("access_token"):
        print("OAuth token exchange did not return an access token.", file=sys.stderr)
        return 1
    if not token_payload.get("refresh_token"):
        print("OAuth token exchange did not return a refresh token.", file=sys.stderr)
        return 1

    expires_in = int(token_payload.get("expires_in") or 3600)
    base_url = _validate_xai_base_url(
        os.environ.get("X_SEARCH_MCP_XAI_BASE_URL")
        or os.environ.get("XAI_BASE_URL")
        or DEFAULT_XAI_BASE_URL
    )
    _write_auth(
        {
            "provider": "xai-oauth",
            "access_token": str(token_payload["access_token"]),
            "refresh_token": str(token_payload.get("refresh_token") or ""),
            "id_token": str(token_payload.get("id_token") or ""),
            "token_type": str(token_payload.get("token_type") or "Bearer"),
            "scope": str(token_payload.get("scope") or XAI_OAUTH_SCOPE),
            "expires_at": _now() + expires_in,
            "base_url": base_url,
            "token_endpoint": token_endpoint,
            "redirect_uri": redirect_uri,
            "created_at": _now(),
            "updated_at": _now(),
        }
    )
    print(f"Stored xAI OAuth credential in {AUTH_PATH}")
    return 0


def auth_status(as_json: bool = False) -> int:
    status = x_search_status()
    if as_json:
        print(json.dumps(status, ensure_ascii=False))
    else:
        print(f"credential_available: {status['credential_available']}")
        print(f"active_source: {status['active_source'] or 'none'}")
        print(f"state_path: {status['state_path']}")
        print(f"oauth_present: {status['oauth']['present']}")
        print(f"env_XAI_API_KEY: {status['env']['XAI_API_KEY']}")
        if status.get("error"):
            print(f"error: {status['error']}")
    return 0


def auth_logout() -> int:
    removed = _delete_auth()
    print(f"removed: {str(removed).lower()}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="x-search-mcp",
        description="Standalone stdio MCP server for xAI X Search (Grok reads X posts and answers with citations).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="Run the MCP server over stdio.")
    auth = sub.add_parser("auth", help="Manage the optional xAI OAuth login.")
    auth_sub = auth.add_subparsers(dest="auth_command", required=True)
    login = auth_sub.add_parser("login")
    login.add_argument("--no-browser", action="store_true")
    login.add_argument("--timeout", type=int, default=300)
    status = auth_sub.add_parser("status")
    status.add_argument("--json", action="store_true")
    auth_sub.add_parser("logout")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        return serve()
    if args.command == "auth":
        if args.auth_command == "login":
            return auth_login(no_browser=args.no_browser, timeout_seconds=args.timeout)
        if args.auth_command == "status":
            return auth_status(as_json=args.json)
        if args.auth_command == "logout":
            return auth_logout()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
