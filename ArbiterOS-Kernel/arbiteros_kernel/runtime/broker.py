"""Two local-only listeners: constrained HTTP egress and a model Gateway relay.

Runs in the trusted broker container as UID 1001, outside the agent filesystem
and PID namespace. The firewall permits only the broker and its trusted Docker
DNS forwarding service to connect outside. Proxy environment variables are convenience,
not the enforcement boundary.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import socket
import ssl
import time
from urllib.parse import urlsplit

from .identity import ATTESTATION, attest
from .profile import SandboxError, domain_name
from .control import CONFIG_PATH, SOCKET_PATH, validate_network

MAX_BODY = 16 * 1024 * 1024
RESPONSE_FIELDS = frozenset({"model", "input", "instructions", "tools", "tool_choice", "parallel_tool_calls", "stream", "store", "reasoning", "text", "temperature", "top_p", "top_logprobs", "max_output_tokens", "previous_response_id", "include", "truncation", "prompt_cache_key", "prompt_cache_retention", "service_tier", "metadata"})
CHAT_FIELDS = frozenset({"model", "messages", "tools", "tool_choice", "parallel_tool_calls", "stream", "stream_options", "temperature", "top_p", "max_tokens", "max_completion_tokens", "response_format", "reasoning_effort", "seed", "stop", "presence_penalty", "frequency_penalty", "logprobs", "top_logprobs", "n", "store", "metadata", "prompt_cache_key", "service_tier"})
HOP_HEADERS = {"connection", "proxy-connection", "proxy-authorization", "proxy-authenticate", "keep-alive", "upgrade", "te", "trailer", "transfer-encoding", "host", "content-length", "expect"}


def validate_local_tool(tool: dict, *, nested: bool = False, allow_search: bool = False) -> None:
    kind = tool.get("type") if isinstance(tool, dict) else None
    if kind in {"function", "custom"}:
        return
    # Client-executed discovery runs inside Codex; hosted search remains disabled.
    if kind == "tool_search" and allow_search and not nested and tool.get("execution") == "client":
        return
    # Codex 0.133 groups its local functions in a Responses API namespace.
    if kind == "namespace" and not nested and isinstance(tool.get("tools"), list):
        for child in tool["tools"]:
            validate_local_tool(child, nested=True)
        return
    raise SandboxError(f"Tool type {str(kind)[:80]!r} is not a local function/custom tool; server-side tools are disabled")


def prepare_model_request(raw: bytes, path: str, config: dict) -> bytes:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise SandboxError("Expected a JSON object")
    # Codex 0.133 emits client telemetry separately from API metadata. It is not
    # needed for tool execution and must not supply Gateway routing context.
    data.pop("client_metadata", None)
    fields = RESPONSE_FIELDS if path == "/v1/responses" else CHAT_FIELDS
    unknown = data.keys() - fields
    if unknown:
        raise SandboxError(f"Unsupported model request fields: {sorted(unknown)}")
    for tool in data.get("tools", []):
        validate_local_tool(tool, allow_search=path == "/v1/responses")
    if isinstance(data.get("input"), list):
        for item in data["input"]:
            if isinstance(item, dict) and item.get("type") == "tool_search_output":
                # Deferred definitions are another entry point for tools, so apply
                # the same local-only check to every tool returned by discovery.
                if item.get("execution") != "client" or not isinstance(item.get("tools"), list):
                    raise SandboxError("Only client-executed tool search results are supported")
                for tool in item["tools"]:
                    validate_local_tool(tool)
    data["model"] = config["model"]
    # Scope sessions to the instance, even if two clients use identical cache keys.
    cache = str(data.get("prompt_cache_key", "default"))
    data["prompt_cache_key"] = config["instance_id"] + ":" + hashlib.sha256(cache.encode()).hexdigest()[:24]
    # Drop all client metadata: includes internal callback/role/policy bypass flags.
    data["metadata"] = {ATTESTATION: attest(config["instance_id"], config["identity_key"])}
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


async def resolve_public(host: str, port: int) -> list[tuple]:
    records = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not records:
        raise SandboxError("DNS returned no addresses")
    for family, _, _, _, addr in records:
        ip = ipaddress.ip_address(addr[0])
        if not ip.is_global or ip.is_multicast or (isinstance(ip, ipaddress.IPv6Address) and (ip.ipv4_mapped or ip.sixtofour or ip.teredo)):
            raise SandboxError("Private, local, multicast and transition addresses are forbidden")
    return records


async def open_public(host: str, port: int):
    # Resolve once, check every address, and connect to a checked literal (no DNS rebinding).
    records = await resolve_public(host, port)
    error = None
    for family, _, _, _, addr in records:
        try:
            return await asyncio.wait_for(asyncio.open_connection(addr[0], port, family=family), 10)
        except OSError as exc:
            error = exc
    raise SandboxError("Destination unavailable") from error


class Broker:
    def __init__(self, config: dict):
        self.config = config
        self.allowed = {domain_name(x) for x in config["allowed_hosts"]}
        self.slots = asyncio.Semaphore(64)
        self.connections = {}
        self.control_lock = asyncio.Lock()
        self.revision = 0

    def network_config(self):
        return {"allowed_hosts": sorted(self.allowed), "allowed_ports": sorted(set(self.config["allowed_ports"]))}

    async def apply_network(self, value):
        network = validate_network(value)
        self.config = {**self.config, **network}
        self.allowed = set(network["allowed_hosts"])
        self.revision += 1
        # Include in-flight DNS/connect attempts: revocation must also prevent
        # a request validated under the old rules from connecting later.
        revoked = [task for task, (host, port) in list(self.connections.items())
                   if host not in self.allowed or port not in network["allowed_ports"]]
        for task in revoked:
            task.cancel()
        if revoked:
            await asyncio.gather(*revoked, return_exceptions=True)
        self.audit("network_config_updated", revision=self.revision, config=network,
                   connections_closed=len(revoked))
        return len(revoked)

    async def serve_control(self, reader, writer):
        try:
            command = json.loads(await asyncio.wait_for(reader.readline(), 5))
            if not isinstance(command, dict) or set(command) != {"action"}:
                raise SandboxError("Expected a control action")
            async with self.control_lock:
                closed = 0
                if command["action"] == "reload":
                    closed = await self.apply_network(json.loads(CONFIG_PATH.read_text()))
                elif command["action"] != "get":
                    raise SandboxError("Unknown control action")
                response = {"ok": True, "protocol": 1, "network": self.network_config(),
                            "revision": self.revision, "connections_closed": closed}
        except (ValueError, OSError, SandboxError, TimeoutError) as exc:
            response = {"ok": False, "error": str(exc)}
        try:
            writer.write(json.dumps(response).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()

    def audit(self, kind: str, **fields):
        print(json.dumps({"ts": time.time(), "sandbox_id": self.config["instance_id"], "kind": kind, **fields}), flush=True)

    async def reply(self, writer, code: int, message: str):
        body = json.dumps({"error": message}).encode()
        writer.write(f"HTTP/1.1 {code} {'OK' if code == 200 else 'Rejected'}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        await writer.drain()

    async def request(self, reader):
        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
        lines = header[:-4].decode("ascii").split("\r\n")
        method, target, version = lines[0].split(" ")
        if version != "HTTP/1.1" or len(target) > 8192:
            raise SandboxError("Expected HTTP/1.1")
        headers = {}
        for line in lines[1:]:
            key, value = line.split(":", 1)
            if not key or key.lower() in headers or any(c not in "!#$%&'*+-.^_`|~0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ" for c in key):
                raise SandboxError("Invalid or duplicate header")
            if any(ord(c) < 32 and c != "\t" for c in value):
                raise SandboxError("Invalid header value")
            headers[key.lower()] = value.strip()
        if "transfer-encoding" in headers or "upgrade" in headers or "expect" in headers:
            raise SandboxError("Chunked requests, upgrades and Expect are unsupported")
        length = headers.get("content-length", "0")
        if not length.isdigit() or len(length) > 9 or int(length) > MAX_BODY:
            raise SandboxError("Invalid or oversized request body")
        body = await asyncio.wait_for(reader.readexactly(int(length)), 30)
        return method, target, headers, body

    def destination(self, target: str, method: str) -> tuple[str, int, str]:
        url = urlsplit("//" + target if method == "CONNECT" else target)
        if not url.hostname or url.username or url.password or url.fragment:
            raise SandboxError("Invalid destination")
        host = domain_name(url.hostname)
        port = url.port or (443 if method == "CONNECT" else 80)
        if host not in self.allowed or port not in self.config["allowed_ports"]:
            raise SandboxError("Destination is not in current allowed_hosts/allowed_ports")
        if method == "CONNECT":
            if port != 443 or url.path or url.query:
                raise SandboxError("CONNECT is limited to port 443")
        elif url.scheme != "http" or port != 80:
            raise SandboxError("Use HTTP on port 80 or CONNECT on port 443")
        return host, port, (url.path or "/") + ("?" + url.query if url.query else "")

    async def pipe(self, reader, writer):
        while chunk := await asyncio.wait_for(reader.read(65536), 300):
            writer.write(chunk)
            await writer.drain()

    async def serve_client(self, reader, writer, *, model: bool):
        upstream = None
        sent = False
        target_host = None
        try:
            # Bound concurrent work without holding unlimited waiting connections.
            await asyncio.wait_for(self.slots.acquire(), 0.1)
        except TimeoutError:
            writer.close()
            return
        try:
            method, target, headers, body = await self.request(reader)
            if model:
                if method == "GET" and target == "/health":
                    await self.reply(writer, 200, "ready")
                    return
                if method != "POST" or target not in {"/v1/responses", "/v1/chat/completions"}:
                    raise SandboxError("Only model POST endpoints are exposed")
                body = prepare_model_request(body, target, self.config)
                url = urlsplit(self.config["gateway_url"])
                ssl_context = ssl.create_default_context() if url.scheme == "https" else None
                remote, upstream = await asyncio.wait_for(asyncio.open_connection(url.hostname, url.port or (443 if ssl_context else 80), ssl=ssl_context), 10)
                lines = [f"POST {target} HTTP/1.1", f"Host: {url.netloc}", "Content-Type: application/json", f"Content-Length: {len(body)}", "Connection: close"]
                if self.config.get("gateway_key"):
                    lines.append("Authorization: Bearer " + self.config["gateway_key"])
                upstream.write(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
                await upstream.drain()
                self.audit("model_forward", endpoint=target)
                # Preserve raw chunk framing and SSE; do not buffer model responses.
                sent = True
                await self.pipe(remote, writer)
            else:
                try:
                    target_host = urlsplit("//" + target if method == "CONNECT" else target).hostname
                except ValueError:
                    pass
                if method not in {"CONNECT", "GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
                    raise SandboxError("Unsupported HTTP method")
                host, port, path = self.destination(target, method)
                self.connections[asyncio.current_task()] = (host, port)
                remote, upstream = await open_public(host, port)
                self.audit("network_allow", host=host, port=port, method=method)
                if method == "CONNECT":
                    if body:
                        raise SandboxError("CONNECT cannot have a request body")
                    writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    await writer.drain()
                    sent = True
                    tasks = [asyncio.create_task(self.pipe(reader, upstream)), asyncio.create_task(self.pipe(remote, writer))]
                    try:
                        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                        for task in done:
                            task.result()
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                else:
                    connection_tokens = {x.strip().lower() for x in headers.get("connection", "").split(",")}
                    lines = [f"{method} {path} HTTP/1.1", f"Host: {host}", f"Content-Length: {len(body)}", "Connection: close"]
                    lines += [f"{k}: {v}" for k, v in headers.items() if k not in HOP_HEADERS | connection_tokens and not k.startswith("x-arbiteros-")]
                    upstream.write(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
                    await upstream.drain()
                    sent = True
                    await self.pipe(remote, writer)
        except (SandboxError, ValueError, KeyError, TypeError, OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            reason = str(exc) if isinstance(exc, SandboxError) else type(exc).__name__
            self.audit("request_denied", channel="model" if model else "network", host=target_host, reason=reason)
            if not sent:
                try:
                    await self.reply(writer, 403 if isinstance(exc, SandboxError) else 502, reason)
                except OSError:
                    pass
        finally:
            self.connections.pop(asyncio.current_task(), None)
            self.slots.release()
            if upstream:
                upstream.close()
            writer.close()

    async def run(self):
        if CONFIG_PATH.exists():
            await self.apply_network(json.loads(CONFIG_PATH.read_text()))
        # Unix socket is in the broker's own filesystem, never mounted in agent.
        if os.path.exists(SOCKET_PATH):
            os.unlink(SOCKET_PATH)
        control = await asyncio.start_unix_server(self.serve_control, SOCKET_PATH, limit=65536)
        os.chmod(SOCKET_PATH, 0o600)
        proxy = await asyncio.start_server(lambda r, w: self.serve_client(r, w, model=False), "127.0.0.1", 8080, limit=65536)
        model = await asyncio.start_server(lambda r, w: self.serve_client(r, w, model=True), "127.0.0.1", 8081, limit=65536)
        async with proxy, model, control:
            await asyncio.gather(proxy.serve_forever(), model.serve_forever(), control.serve_forever())


if __name__ == "__main__":
    with open("/run/arbiteros/broker.json") as file:
        config = json.load(file)
    asyncio.run(Broker(config).run())
