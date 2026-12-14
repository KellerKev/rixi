# RIXI Agent (multi-agent engine)

The agent engine: a configuration-driven agent that calls MCP tools and routes generation to a
remote inference backend over the RIXI channel. It runs as a task payload (or locally against a
server) and is independent of the [proxy](../proxy/) and [inference-server](../inference-server/).

## Architecture

A workflow step either calls a **local MCP tool** (filesystem, web search) to gather context, or
sends a generation request to a **remote model task** over the RIXI channel and reads the reply.

```
   ┌──────────────────────────┐
   │      start_agent.py      │   loads a workflow config, runs each step
   │  (ConfigurableMCPAgent)  │
   └──────────────────────────┘
   each step does one of:
     • call a local MCP tool (mcp_servers) to gather context, then
     • generate remotely:  POST /task/{id}/input   {"command":"generate",…}
                           GET  /task/{id}/stream  ◀ {"response":…,"request_id":…}
   …and the result feeds the next step.
```

## Modules

| File | Responsibility |
|------|----------------|
| `ai_agent_framework.py` | Core: AES-GCM helpers, the `RemoteChannel` (encrypted, length-prefixed streaming), the `Agent`/`HaikuAgent` base classes, and `read_pixi_config` / `create_auth_headers`. |
| `mcp_manager.py` | MCP server lifecycle, tool dispatch, config factories, and the YAML config loader. |
| `mcp_servers.py` | The MCP tool servers (filesystem + web search), launched as subprocesses. |
| `mcp_agent.py` | `ConfigurableMCPAgent` — the workflow engine (tool calls, generation, context resolution, post-processing). |
| `start_agent.py` | `GenericAgentRunner` — the CLI entry point that loads a config and runs a workflow. |

## Run

```bash
pixi install
pixi run agent            # = python start_agent.py (defaults to agent_config.example.yaml)
pixi run test             # pytest tests/
```

`start_agent.py` takes `--task-id`, `--aes-key`, `--config`, `--workflow`, `--topic`, etc. To run
against a model serving in a keep-alive task, pass that task's id:

```console
$ pixi run python start_agent.py \
    --server https://gpu-box:9000 --task-id 1ce0-inference \
    --config agent_config.example.yaml --workflow research_workflow --topic "fusion energy"
```

## MCP tool servers

The manager spawns each tool server as its own subprocess by module name:

```bash
python -m mcp_servers filesystem /workspace   # read/write/list/create within a root
python -m mcp_servers web_search              # DuckDuckGo/Searx/Google (honest failure if none)
```

These command arrays appear in the `mcp.servers[].command` entries of the config files — keep
them in sync with the module if you rename it.

## SMCP (Secure MCP)

The agent's MCP interface also speaks **SMCP** ([github.com/KellerKev/smcp](https://github.com/KellerKev/smcp))
— a WebSocket MCP variant with a Fernet-encrypted, HMAC-signed envelope and a
`handshake → auth → capability_discovery → tool_invoke` flow. It interoperates with the same
ecosystem as malgra (server) and wolfgang (client). Both directions are supported, all in
[`smcp.py`](smcp.py):

**Client** — consume an external SMCP server's tools, as just another transport in the MCP manager.
Add an `mcp.servers` entry with `transport: smcp` and the tools appear alongside your other MCP
tools (existing `command`/stdio servers are unchanged — `transport` defaults to `stdio`):

```yaml
mcp:
  servers:
    - name: "malgra"
      transport: "smcp"
      url: "ws://localhost:8767"
      api_key: "demo_key_123"
      secret_key: "my_secret_key_2024"   # shared Fernet/HMAC secret (must match the server)
```

**Server** — expose rixi's own MCP tools (filesystem, web search) over SMCP so other agents can
call them securely:

```bash
RIXI_SMCP_SECRET=my_secret_key_2024 RIXI_SMCP_API_KEY=demo_key_123 \
  pixi run smcp-serve -- --bind 127.0.0.1:8770 --root /workspace
```

**SMCP 4.0** (SMCP protocol §10) replaces the shared secret with keys of each party's own: the server
signs the handshake with its identity key, each session gets its own keys from an X25519 exchange, and
every message is bound to its place. Version 3 stays available next to it.

```bash
# server: answers 4.0 (and 3, unless --v4-only); prints its key for clients to pin
pixi run smcp-serve -- --identity-key ~/.rixi/smcp_identity.key --v4-only \
  --client-key my-agent=<the agent's key, hex>          # this key alone signs my-agent in
```

```yaml
    - name: "tools"
      transport: "smcp"
      url: "wss://tools.example:8770"
      server_key: "<the server's key, hex>"          # set: SMCP 4.0 only, no other key accepted
      identity_key: "~/.rixi/smcp_client.key"         # optional: our own key, which the server may register
      api_key: "…"                                     # optional with a registered key
```

See [`smcp_config.example.toml`](smcp_config.example.toml) for the server config, and
[`../examples/agent-demos/smcp_probe.py`](../examples/agent-demos/smcp_probe.py) for a
handshake→auth→discover→invoke connectivity probe.

**A2A federation.** rixi is a full SMCP federation peer (send *and* receive). The server accepts
`federated_key_exchange` / `federated_forward` (invoked over `tool_invoke`, off by default), and
`SMCPClient.federated_forward` delegates a client-authorized task to a downstream node carrying the
user's identity. Signed forwarding proofs (HMAC or per-node PS256 with algorithm pinning),
forward-secret P-256 ECDH, AES-256-GCM (session-id AAD), and RS256 client tokens live in
[`smcp_federation.py`](smcp_federation.py), verified against the shared cross-language conformance
vectors. The handshake also negotiates the protocol version by MAJOR component.

Every forwarded request carries a **delegation chain** (SMCP spec §6): one signed link per hop,
each able only to narrow permissions, tools, the remaining hop budget and the lifetime. The
receiver verifies the whole chain and runs the task inside the narrowed scope (`task:<type>` and
any named `tool`); a federation dispatch gets it as `metadata["delegation"]` and can delegate a
sub-task further with `federated_forward(..., context=metadata["delegation_context"],
scope=...)`. `federation_require_chain=True` refuses peers that forward without a chain; client
tokens can bound chains with `max_delegation_depth`, `tools` and `origin_node`.

A forwarded task can also report back (SMCP spec §9). `federated_forward(..., inbox=...)` sends a
**reply ticket**, which the forwarding proof binds through `reply_tip`. The worker answers with
numbered **result messages** (`accepted`, `running`, `done`, `failed`, …), each signed with the key
the worker signs its proofs with. A result carries no authority and runs nothing at the sender.
The sender fetches results with `SMCPClient.federated_poll_results` (`federated_result_poll`, long
poll of up to 25 s). Alternatively the worker pushes them to the sender's server with
`federated_push_results` (`federated_result`), which lands them in `server.federation_results`.

On the worker, a task that finishes in the dispatch reports `done` with what the dispatch returned.
A dispatch that keeps working sets `metadata["reply_pending"] = True` and reports with
`server.post_result(metadata["reply_ticket"], status, result=...)`. An exception reports `failed`.
HS256 signatures use `federation_hmac_secret`, never the session-token key. `federation_proof_key_pem`
signs results with PS256 instead.

## Configuration

`agent_config.example.yaml` is the in-place template (the default for `start_agent.py` and what
the tests load). Fully-populated demo configs live with the demos in
[`../examples/agent-demos/`](../examples/agent-demos/). Two alternative ways to drive this engine
— a lightweight `simple_agent.py` and a `crewai_integration.py` bridge — also live there.
