"""Real MCP ClientSession hub connecting to all four Kirana stdio servers."""

from __future__ import annotations

import json
import os
import secrets
import sys
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters, stdio_client

from kirana.cloud_config import CLOUD_ENV, cloud_enabled
from kirana.inventree import INVENTREE_ENV
from kirana.security import issue_scope_token, redact_sensitive


@dataclass
class ToolCallRecord:
    """Captured evidence of a single real MCP ClientSession tool call."""

    server: str
    tool: str
    arguments: dict[str, Any]
    outcome: dict[str, Any]
    ok: bool
    duration_ms: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


SERVER_MODULES: dict[str, str] = {
    "inventory": "kirana.servers.inventory_server",
    "customer_history": "kirana.servers.customer_server",
    "billing": "kirana.servers.billing_server",
    "supplier_comms": "kirana.servers.supplier_server",
    "inventory_analytics": "kirana.servers.inventory_analytics_server",
}


class KiranaMCPHub:
    """Manages four live MCP ClientSession connections over stdio."""

    def __init__(
        self,
        db_path: Path | str,
        drafts_dir: Path | str = Path("data/supplier_drafts"),
        scope_secret: str | None = None,
        on_trace: Callable[[ToolCallRecord], None] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.drafts_dir = Path(drafts_dir)
        self.scope_secret = scope_secret or secrets.token_hex(32)
        self.on_trace = on_trace
        self._stack: AsyncExitStack | None = None
        self.sessions: dict[str, ClientSession] = {}
        self.discovered_tools: dict[str, list[str]] = {}
        self.discovered_resources: dict[str, list[str]] = {}
        self.trace: list[ToolCallRecord] = []

    async def __aenter__(self) -> KiranaMCPHub:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def connect(self) -> None:
        """Spawn all four MCP servers over stdio and run MCP discovery."""
        if self._stack is not None:
            return
        self._stack = AsyncExitStack()
        child_env = {
            "KIRANA_DB_PATH": str(self.db_path),
            "KIRANA_DRAFTS_DIR": str(self.drafts_dir),
            "KIRANA_SCOPE_SECRET": self.scope_secret,
            **{key: os.environ[key] for key in CLOUD_ENV if key in os.environ},
        }
        try:
            for server_name, module_name in SERVER_MODULES.items():
                env = dict(child_env)
                if server_name == "supplier_comms":
                    env.update({key: os.environ[key] for key in INVENTREE_ENV if key in os.environ})
                params = StdioServerParameters(
                    command=sys.executable,
                    args=["-m", module_name],
                    env=env,
                )
                read, write = await self._stack.enter_async_context(stdio_client(params))
                session = await self._stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                tools_result = await session.list_tools()
                resources_result = await session.list_resources()
                self.sessions[server_name] = session
                self.discovered_tools[server_name] = [t.name for t in tools_result.tools]
                self.discovered_resources[server_name] = [str(r.uri) for r in resources_result.resources]
        except Exception:
            await self.close()
            raise

    async def close(self) -> None:
        """Close all MCP client sessions cleanly."""
        if self._stack is not None:
            await self._stack.aclose()
            self._stack = None
            self.sessions.clear()

    def issue_token(self, scope: str) -> str:
        """Mint a session-scoped HMAC token for privileged MCP mutations."""
        return issue_scope_token(scope, subject="kirana-orchestrator", secret=self.scope_secret)

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Invoke an MCP tool over its ClientSession and record redacted trace evidence."""
        session = self.sessions[server_name]
        args = dict(arguments or {})
        start = time.perf_counter()
        result = await session.call_tool(tool_name, args)
        duration_ms = round((time.perf_counter() - start) * 1000.0, 2)

        if result.is_error:
            payload = {"ok": False, "error": "TOOL_FAILED", "message": "The store operation failed. Please retry."}
        elif result.structured_content is not None:
            payload = dict(result.structured_content)
        else:
            raw_text = "".join(getattr(block, "text", "") for block in result.content)
            payload = json.loads(raw_text) if raw_text else {}

        redacted_args = {"scope_token": "[REDACTED_SCOPE_TOKEN]", "photo_data": "[PHOTO_UPLOAD]"}
        safe_args = {
            k: redacted_args[k] if k in redacted_args else json.loads(redact_sensitive(json.dumps(v)))
            for k, v in args.items()
        }
        ok = not bool(result.is_error) and payload.get("ok", True) is not False
        record = ToolCallRecord(
            server=server_name,
            tool=tool_name,
            arguments=safe_args,
            outcome=payload,
            ok=ok,
            duration_ms=duration_ms,
        )
        self.trace.append(record)
        if cloud_enabled() and len(self.trace) > 256:
            del self.trace[:-256]
        if self.on_trace is not None:
            self.on_trace(record)
        return payload

    async def read_resource(self, server_name: str, uri: str) -> str:
        """Read an MCP resource URI from the specified server."""
        session = self.sessions[server_name]
        res = await session.read_resource(uri)
        return "".join(getattr(item, "text", "") for item in res.contents)
