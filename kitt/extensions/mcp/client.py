"""MCP JSON-RPC 2.0 client with single-owner event-loop lifecycle."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional

from kitt.extensions.errors import (
    MCPError,
    MCPProtocolError,
    MCPTimeoutError,
    MCPTransportError,
)
from kitt.extensions.mcp.models import (
    MCPPrompt,
    MCPResource,
    MCPServerConfig,
    MCPServerState,
    MCPTool,
)
from kitt.extensions.mcp.transport import MCPTransport

logger = logging.getLogger("kitt.extensions.mcp.client")


class MCPClient:
    def __init__(
        self,
        config: MCPServerConfig,
        transport: MCPTransport,
    ):
        self.config = config
        self.transport = transport
        self.state = MCPServerState.DISCONNECTED
        self._request_id = 0
        self._pending_requests: Dict[
            int, asyncio.Future[Dict[str, Any]]
        ] = {}
        self._reader_task: Optional[asyncio.Task] = None
        self._resource_cache = OrderedDict()
        self._resource_cache_bytes = 0
        self._resource_generation = 0
        self._catalog_generation = 0
        self._resources_snapshot = None
        self._on_tools_changed = None
        self._server_info: Dict[str, Any] = {}
        self._server_capabilities: Dict[str, Any] = {}
        self._owner_loop: Optional[
            asyncio.AbstractEventLoop
        ] = None

    @property
    def owner_loop(
        self,
    ) -> Optional[asyncio.AbstractEventLoop]:
        return self._owner_loop

    async def connect(self) -> None:
        current_loop = asyncio.get_running_loop()
        if self.state == MCPServerState.CONNECTED:
            if self._owner_loop is not current_loop:
                raise MCPError(
                    "MCP client is already connected on another event loop"
                )
            return

        self._clear_read_cache()
        self._owner_loop = current_loop
        self.state = MCPServerState.CONNECTING
        try:
            await self.transport.connect()
            self._reader_task = asyncio.create_task(
                self._read_loop()
            )
            init_params = {
                "protocolVersion": "2024-11-05",
                "capabilities": {
                    "tools": {"listChanged": True},
                    "resources": {"listChanged": True},
                    "prompts": {"listChanged": True},
                },
                "clientInfo": {
                    "name": "KITT Agent CLI",
                    "version": "1.0.0",
                },
            }
            response = await self._send_request(
                "initialize",
                init_params,
                timeout=self.config.timeout_seconds,
            )
            self._server_info = response.get("serverInfo", {})
            self._server_capabilities = response.get(
                "capabilities", {}
            )
            await self.transport.send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                    "params": {},
                }
            )
            self.state = MCPServerState.CONNECTED
        except asyncio.CancelledError:
            # The manager owns cleanup for a cancelled connection attempt.
            raise
        except Exception as exc:
            self.state = MCPServerState.FAILED
            try:
                await self.disconnect()
            except Exception:
                logger.debug(
                    "MCP cleanup after failed connect failed",
                    exc_info=True,
                )
            raise MCPError(
                f"Failed to initialize MCP server "
                f"'{self.config.server_id}': {exc}"
            ) from exc

    async def disconnect(self) -> None:
        self.state = MCPServerState.STOPPING
        self._clear_read_cache()
        task, self._reader_task = self._reader_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.debug(
                    "MCP reader task shutdown failed",
                    exc_info=True,
                )

        for future in tuple(self._pending_requests.values()):
            if not future.done():
                future.cancel()
        self._pending_requests.clear()

        await self.transport.close()
        self.state = MCPServerState.DISCONNECTED
        self._owner_loop = None

    def call_tool_sync(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
    ) -> str:
        """Bridge ToolRegistry worker threads to the MCP owner loop."""
        loop = self._owner_loop
        if (
            loop is None
            or not loop.is_running()
            or self.state != MCPServerState.CONNECTED
        ):
            raise MCPError(
                f"MCP server '{self.config.server_id}' is not connected"
            )

        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            raise MCPError(
                "Synchronous MCP tool dispatch cannot block the MCP owner "
                "event loop; execute the KITT turn on a worker thread"
            )

        future = asyncio.run_coroutine_threadsafe(
            self.call_tool(tool_name, arguments),
            loop,
        )
        try:
            return future.result(
                timeout=max(
                    1.0,
                    self.config.timeout_seconds + 1.0,
                )
            )
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise MCPTimeoutError(
                f"MCP tool '{tool_name}' timed out after "
                f"{self.config.timeout_seconds}s"
            ) from exc

    async def _list_pages(self, method: str, field: str) -> list:
        """Bound discovery to avoid loops and excessive server round trips."""
        items = []
        cursor = None
        seen = set()
        for _ in range(16):
            response = await self._send_request(method, {"cursor": cursor} if cursor else {},
                                                timeout=self.config.timeout_seconds)
            page = response.get(field, [])
            if not isinstance(page, list) or len(items) + len(page) > 2048:
                raise MCPProtocolError("MCP catalog exceeds item bounds")
            items.extend(page)
            cursor = response.get("nextCursor")
            if cursor is None:
                return items
            if not isinstance(cursor, str) or not cursor or len(cursor) > 4096 or cursor in seen:
                raise MCPProtocolError("Invalid or repeated MCP catalog cursor")
            seen.add(cursor)
        raise MCPProtocolError("MCP catalog exceeds page bounds")

    def _invalidate_resources(self, uri=None):
        self._resource_generation += 1
        if uri is None:
            self._resource_cache.clear()
            self._resource_cache_bytes = 0
            self._resources_snapshot = None
        else:
            cached = self._resource_cache.pop(uri, None)
            if cached is not None:
                self._resource_cache_bytes -= cached[2]

    def _clear_read_cache(self):
        self._invalidate_resources()
        self._catalog_generation += 1

    def _notification(self, message):
        method = message.get("method")
        if method == "notifications/resources/list_changed":
            self._invalidate_resources()
        elif method == "notifications/resources/updated":
            params = message.get("params")
            uri = params.get("uri") if isinstance(params, dict) else None
            self._invalidate_resources(uri if isinstance(uri, str) else None)
        elif method == "notifications/tools/list_changed":
            self._catalog_generation += 1
            if self._on_tools_changed is not None:
                self._on_tools_changed()

    async def list_tools(self) -> List[MCPTool]:
        tools: List[MCPTool] = []
        for item in await self._list_pages("tools/list", "tools"):
            if not isinstance(item, dict) or "name" not in item:
                continue
            name = str(item["name"])
            if (
                self.config.deny_tools
                and name in self.config.deny_tools
            ):
                continue
            if (
                self.config.allow_tools is not None
                and name not in self.config.allow_tools
            ):
                continue
            tools.append(
                MCPTool(
                    server_id=self.config.server_id,
                    name=name,
                    description=item.get("description", ""),
                    input_schema=item.get("inputSchema", {}),
                )
            )
        return tools

    async def call_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
    ) -> str:
        response = await self._send_request(
            "tools/call",
            {"name": tool_name, "arguments": arguments},
            timeout=self.config.timeout_seconds,
        )
        text_parts = [
            item.get("text", "")
            for item in response.get("content", [])
            if isinstance(item, dict)
            and item.get("type") == "text"
        ]
        result_text = (
            "\n".join(text_parts)
            if text_parts
            else json.dumps(response)
        )
        encoded = result_text.encode("utf-8")
        if len(encoded) > self.config.max_output_bytes:
            result_text = (
                encoded[: self.config.max_output_bytes]
                .decode("utf-8", "ignore")
                + "\n... [TRUNCATED: MCP Output Exceeded Max Bounds]"
            )
        if response.get("isError"):
            raise MCPError(
                f"MCP tool '{tool_name}' returned error: {result_text}"
            )
        return result_text

    async def list_resources(self, *, use_cache: bool = False) -> List[MCPResource]:
        from dataclasses import replace
        self._assert_cache_owner()
        cached = self._resources_snapshot
        if use_cache and cached is not None and time.monotonic() < cached[0]:
            return [replace(item) for item in cached[1]]
        generation = self._resource_generation
        resources: List[MCPResource] = []
        for item in await self._list_pages("resources/list", "resources"):
            if isinstance(item, dict) and "uri" in item:
                resources.append(
                    MCPResource(
                        server_id=self.config.server_id,
                        uri=item["uri"],
                        name=item.get("name", item["uri"]),
                        description=item.get("description", ""),
                        mime_type=item.get("mimeType"),
                    )
                )
        if use_cache and generation == self._resource_generation and len(resources) <= 256:
            self._resources_snapshot = (time.monotonic() + 30, tuple(replace(item) for item in resources))
        return resources

    def _assert_cache_owner(self):
        if self._owner_loop is not None and asyncio.get_running_loop() is not self._owner_loop:
            raise MCPError("MCP resource access attempted from a non-owner event loop")

    async def read_resource(self, uri: str, *, use_cache: bool = False) -> str:
        self._assert_cache_owner()
        if not isinstance(uri, str) or not uri or len(uri) > 4096:
            raise ValueError("Invalid resource URI")
        cached = self._resource_cache.pop(uri, None)
        if cached is not None:
            if use_cache and self.state == MCPServerState.CONNECTED and time.monotonic() < cached[0]:
                self._resource_cache[uri] = cached
                return cached[1]
            self._resource_cache_bytes -= cached[2]
        generation = self._resource_generation
        response = await self._send_request("resources/read", {"uri": uri},
                                            timeout=self.config.timeout_seconds)
        parts = []
        size = 0
        for item in response.get("contents", []):
            text = item.get("text") if isinstance(item, dict) else None
            if not isinstance(text, str):
                continue
            size += len(text.encode("utf-8")) + (1 if parts else 0)
            if size > self.config.max_output_bytes:
                raise MCPProtocolError("MCP resource exceeds configured output bounds")
            parts.append(text)
        body = "\n".join(parts)
        if (use_cache and self.state == MCPServerState.CONNECTED
                and generation == self._resource_generation and size <= 65536):
            # Concurrent readers may have populated the same URI while awaiting I/O.
            previous = self._resource_cache.pop(uri, None)
            if previous is not None:
                self._resource_cache_bytes -= previous[2]
            while self._resource_cache and (len(self._resource_cache) >= 16 or self._resource_cache_bytes + size > 262144):
                _, removed = self._resource_cache.popitem(last=False)
                self._resource_cache_bytes -= removed[2]
            self._resource_cache[uri] = (time.monotonic() + 30, body, size)
            self._resource_cache_bytes += size
        return body

    async def list_prompts(self) -> List[MCPPrompt]:
        response = await self._send_request(
            "prompts/list", {}
        )
        prompts: List[MCPPrompt] = []
        for item in response.get("prompts", []):
            if isinstance(item, dict) and "name" in item:
                prompts.append(
                    MCPPrompt(
                        server_id=self.config.server_id,
                        name=item["name"],
                        description=item.get("description", ""),
                        arguments=item.get("arguments", []),
                    )
                )
        return prompts

    async def _send_request(
        self,
        method: str,
        params: Dict[str, Any],
        timeout: float = 30.0,
    ) -> Dict[str, Any]:
        if (
            self._owner_loop is not None
            and asyncio.get_running_loop() is not self._owner_loop
        ):
            raise MCPError(
                "MCP request attempted from a non-owner event loop"
            )

        self._request_id += 1
        request_id = self._request_id
        future: asyncio.Future[
            Dict[str, Any]
        ] = asyncio.get_running_loop().create_future()
        self._pending_requests[request_id] = future
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }

        try:
            await self.transport.send(payload)
            return await asyncio.wait_for(
                future, timeout=timeout
            )
        except asyncio.TimeoutError as exc:
            raise MCPTimeoutError(
                f"MCP request '{method}' (id={request_id}) timed out "
                f"after {timeout}s."
            ) from exc
        finally:
            self._pending_requests.pop(request_id, None)

    async def _read_loop(self) -> None:
        try:
            while True:
                message = await self.transport.receive()
                request_id = message.get("id")
                if request_id is None and isinstance(message.get("method"), str):
                    self._notification(message)
                    continue
                if request_id not in self._pending_requests:
                    continue
                future = self._pending_requests[request_id]
                if future.done():
                    continue
                if "error" in message:
                    error = message["error"]
                    future.set_exception(
                        MCPProtocolError(
                            "MCP server error "
                            f"({error.get('code', 'unknown')}): "
                            f"{error.get('message', '')}"
                        )
                    )
                else:
                    future.set_result(
                        message.get("result", {})
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.state = MCPServerState.DEGRADED
            self._clear_read_cache()
            if self._on_tools_changed is not None:
                self._on_tools_changed()
            wrapped = MCPTransportError(
                f"MCP reader loop failed: {exc}"
            )
            for future in tuple(
                self._pending_requests.values()
            ):
                if not future.done():
                    future.set_exception(wrapped)
            logger.debug(
                "MCP read loop ended with error: %s",
                exc,
            )
