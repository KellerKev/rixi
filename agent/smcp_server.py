#!/usr/bin/env python3
"""Expose rixi's MCP tools over SMCP (Secure MCP).

Wraps the existing tool handlers in mcp_servers.py (filesystem + web search) as an
SMCP capability set and serves them over a Fernet/HMAC WebSocket, so any SMCP client
(wolfgang, malgra's probe, or rixi's own agent in client mode) can securely discover
and invoke them.

Run:
    python smcp_server.py --bind 127.0.0.1:8770 --secret-key … --api-key …
    pixi run smcp-serve

Secrets may also come from the environment: RIXI_SMCP_SECRET, RIXI_SMCP_API_KEY,
RIXI_SMCP_JWT_SECRET.
"""
from __future__ import annotations

import argparse
import asyncio
import os

from mcp_servers import MCPFilesystemHandler, MCPWebSearchHandler
from smcp import SMCPToolServer

# Curated parameter schemas (JSON-Schema "properties") + descriptions for the tools.
_TOOL_META = {
    "read_file": ("Read a file within the server root",
                  {"path": {"type": "string"}, "encoding": {"type": "string"}}),
    "write_file": ("Write a file within the server root",
                   {"path": {"type": "string"}, "content": {"type": "string"}}),
    "list_directory": ("List a directory within the server root",
                       {"path": {"type": "string"}}),
    "create_directory": ("Create a directory within the server root",
                         {"path": {"type": "string"}}),
    "web_search": ("Web search across configured backends",
                   {"query": {"type": "string"}, "num_results": {"type": "integer"}}),
    "search_documents": ("Search for documents of a given type",
                         {"query": {"type": "string"}, "doc_type": {"type": "string"}}),
}


def build_tool_registry(root: str = ".", search_api_key: str = ""):
    """Build the SMCP tool registry from rixi's MCP handlers."""
    fs = MCPFilesystemHandler(root)
    ws = MCPWebSearchHandler(search_api_key or os.getenv("SEARCH_API_KEY"))
    registry = {}
    for handler in (fs, ws):
        for name in handler.get_available_tools():
            desc, params = _TOOL_META.get(name, (f"rixi tool {name}", {}))
            registry[name] = {
                "description": desc,
                "parameters": params,
                # handle_tool_call is async → the SMCP server awaits the coroutine.
                "handler": (lambda p, h=handler, n=name: h.handle_tool_call(n, p)),
            }
    return registry


def _parse_bind(bind: str):
    host, _, port = bind.partition(":")
    return host or "127.0.0.1", int(port or "8770")


async def _run(server: SMCPToolServer, host: str, port: int, tls=None):
    await server.serve(host, port, ssl=tls)
    print(f"🔐 rixi SMCP server on {'wss' if tls else 'ws'}://{host}:{port} — "
          f"tools: {list(server.tools)}")
    if server.identity is not None:
        from smcp_v4 import public_hex
        print(f"   SMCP 4.0{' only' if server.v4_only else ' + 3'}; server key {public_hex(server.identity)}")
    await asyncio.Future()  # run forever


def main():
    ap = argparse.ArgumentParser(description="rixi SMCP tool server")
    ap.add_argument("--bind", default="127.0.0.1:8770", help="host:port to listen on (default loopback)")
    ap.add_argument("--root", default=".", help="filesystem root exposed to read/write tools")
    ap.add_argument("--secret-key", default=os.getenv("RIXI_SMCP_SECRET", ""),
                    help="shared Fernet/HMAC secret (or RIXI_SMCP_SECRET)")
    ap.add_argument("--api-key", default=os.getenv("RIXI_SMCP_API_KEY"),
                    help="required client api_key (or RIXI_SMCP_API_KEY); omit + --allow-open to accept any (dev)")
    ap.add_argument("--jwt-secret",
                    default=os.getenv("RIXI_SMCP_JWT_SECRET", ""),
                    help="HS256 secret for session tokens (or RIXI_SMCP_JWT_SECRET); "
                         "a random one for this process when omitted (never the channel secret)")
    ap.add_argument("--node-id", default=os.getenv("RIXI_SMCP_NODE_ID", "rixi"),
                    help="this node's name (or RIXI_SMCP_NODE_ID); give each node its own")
    ap.add_argument("--allow-open", action="store_true",
                    default=os.getenv("RIXI_SMCP_ALLOW_OPEN", "").lower() in ("1", "true", "yes"),
                    help="accept any client when no api-key is set (dev only; refuses to run open otherwise)")
    ap.add_argument("--tls-cert", default=os.getenv("RIXI_SMCP_TLS_CERT"),
                    help="serve wss:// with this certificate (PEM file)")
    ap.add_argument("--tls-key", default=os.getenv("RIXI_SMCP_TLS_KEY"),
                    help="the private key for --tls-cert (PEM file)")
    ap.add_argument("--search-api-key", default="", help="API key for the web_search tool")
    ap.add_argument("--identity-key", default=os.getenv("RIXI_SMCP_IDENTITY_KEY", ""),
                    help="SMCP 4.0: this node's Ed25519 key file, made on first use (or "
                         "RIXI_SMCP_IDENTITY_KEY); clients pin its public key")
    ap.add_argument("--v4-only", action="store_true",
                    default=os.getenv("RIXI_SMCP_V4_ONLY", "").lower() in ("1", "true", "yes"),
                    help="serve SMCP 4.0 only (then no --secret-key is needed)")
    ap.add_argument("--client-key", action="append", default=[], metavar="AGENT=HEX",
                    help="SMCP 4.0: an agent that must prove this key (repeatable); with no api_key "
                         "the key alone signs it in")
    ap.add_argument("--require-client-key", action="store_true",
                    help="SMCP 4.0: refuse clients that prove no key")
    args = ap.parse_args()

    if not args.secret_key and not args.v4_only:
        ap.error("a --secret-key (or RIXI_SMCP_SECRET) is required, or --v4-only with --identity-key")
    client_keys = {}
    for item in args.client_key:
        agent, _, key = item.partition("=")
        if not agent or len(key) != 64:
            ap.error(f"--client-key wants AGENT=<64 hex>, got {item!r}")
        client_keys.setdefault(agent, []).append(key.lower())

    host, port = _parse_bind(args.bind)
    registry = build_tool_registry(args.root, args.search_api_key)
    try:
        server = SMCPToolServer(
            registry,
            secret_key=args.secret_key,
            jwt_secret=args.jwt_secret,
            api_key=args.api_key,
            node_id=args.node_id,
            allow_open=args.allow_open,
            identity_key=args.identity_key,
            v4_only=args.v4_only,
            client_keys=client_keys,
            require_client_key=args.require_client_key,
        )
    except RuntimeError as exc:
        ap.error(str(exc))
    tls = None
    if args.tls_cert or args.tls_key:
        if not (args.tls_cert and args.tls_key):
            ap.error("--tls-cert and --tls-key go together")
        import ssl
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(args.tls_cert, args.tls_key)
    elif host not in ("127.0.0.1", "localhost", "::1"):
        print("⚠️  no TLS on a public address: pass --tls-cert/--tls-key (or put the server "
              "behind a TLS proxy) so the connection cannot be read or steered on the way")
    try:
        asyncio.run(_run(server, host, port, tls))
    except KeyboardInterrupt:
        print("\nSMCP server shutting down…")


if __name__ == "__main__":
    main()
