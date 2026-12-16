<p align="center">
  <img src="assets/rixi-logo.svg" alt="RIXI" width="300">
</p>

<h1 align="center">RIXI</h1>

<p align="center">
  <b>Run a project on infrastructure you control, in its exact environment, including air-gapped and firewalled machines.</b>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.9%2B-blue.svg" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/pixi-native-yellow.svg" alt="Pixi-native">
</p>

## Why RIXI

Code is written on a laptop, but the work often has to run elsewhere: on a GPU, next to data that
may not leave a network, or on a machine that accepts no inbound connections. Getting it there
usually involves container images, registries, environment drift and firewall exceptions.

Each of these adds effort and risk, and an air-gapped or firewalled target rules most of them out.

RIXI packages a project together with its fully resolved environment, transfers it over an
encrypted channel and runs it on the target as an isolated task, streaming the output back. The
environment that was tested is the environment that runs.

## How it works

```mermaid
flowchart LR
    L[Laptop<br/>code + resolved Pixi environment] -->|encrypted upload| S[RIXI server<br/>on the target machine]
    S --> T[Isolated task]
    T -->|live output| L
    T -.->|MCP back-channel| L
    F[Machine behind a firewall] -->|outbound reverse tunnel| G[RIXI gateway]
    L --> G
```

1. **Package.** The project and its resolved Pixi environment (`.pixi/`) are bundled together, so
   nothing is rebuilt or re-resolved on the target.
2. **Transfer.** The bundle travels over an end-to-end encrypted channel; for an air-gapped machine,
   the environment is included in the upload and the target needs no network.
3. **Run.** The target runs the requested task in an isolated subprocess and streams its output
   back; long runs can be detached and reattached by task identifier.
4. **Reach.** Machines behind a firewall or NAT connect outwards to a gateway over a reverse tunnel,
   so no inbound port has to be opened.

## Capabilities

| Area | What RIXI provides |
|---|---|
| **Reproducible execution** | the exact resolved environment travels with the code; offline bundles for air-gapped targets |
| **Restricted networks** | outbound-only reverse tunnels and a rendezvous gateway for firewalled and NAT'd machines |
| **Provisioning** | one-command machines on Hetzner, Scaleway or AWS; declarative fleets with on-demand provisioning, automatic teardown, cheapest-match scheduling and spending caps |
| **Workloads** | training, inference served through OpenAI-, Anthropic- and Ollama-compatible APIs, long-lived services, ephemeral CI runners, a Metaflow `@rixi` compute backend |
| **Two-way access** | an MCP back-channel through which the remote task can read and write files on the local machine |
| **Agents** | agent orchestration over [SMCP](https://github.com/KellerKev/smcp) 4.0, with delegation chains and results back to the sender |

## Security

- End-to-end AES-256-GCM for data in transit, with optional TLS.
- Per-session keys negotiated over an ephemeral RSA handshake, with use-bounded rotation.
- JWT authentication with a pinned algorithm allow-list.
- Reverse-tunnel keys derived with a per-deployment salt (PBKDF2 and HKDF); the shared secret is
  never transmitted.
- Loopback binding by default; a non-loopback server refuses to start without authentication.
- Hardened extraction of uploads: path-traversal and symlink filtering, size limits.

Details and a hardening checklist are in [SECURITY.md](SECURITY.md).

## Quick start

```bash
# terminal 1: a server on loopback (no authentication needed for local development)
cd server && pixi install && pixi run python rixi_server.py --port 9000

# terminal 2: install the client and run the bundled example on that server
pip install "git+https://github.com/KellerKev/rixi@v0.17.8"   # not yet on PyPI
rixi run --server http://127.0.0.1:9000 --task hello examples/hello
```

From Python:

```python
from rixi import Client

rixi = Client("http://127.0.0.1:9000")
print(rixi.run(".", task="train").output)
```

## Documentation

| Read | For |
|---|---|
| [Complete guide](docs/guide.md) | provisioning, the gateway, Metaflow, CI runners, serving, SMCP, worked examples |
| [Full reference](README_second.md) | every server and client flag, offline internals, architecture, deployment modes |
| [Examples](examples/README.md) | runnable examples by use case |
| Components | [server](server/README.md) · [clients](clients/README.md) · [agent](agent/README.md) · [proxy](proxy/README.md) · [inference server](inference-server/README.md) · [tunnel](tunnel/README.md) · [gateway](gateway/README.md) · [metaflow-rixi](metaflow-rixi/README.md) · [ci-runner](ci-runner/README.md) |
| [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) | how to contribute and report a weakness |

## Projects that work together

Five open projects, one job each: proof, a safe channel, the agent, memory, training. Each works on its own.

```mermaid
flowchart LR
    W["Wolfgang<br/>agent"] -- implements --> O["OAA<br/>proof formats"]
    W -- "tools over" --> S["SMCP<br/>secure channel"]
    W -- "remembers with" --> Z["Zettelkasten memory<br/>agent memory"]
    Z -- "served over" --> S
    R["Rixi<br/>AI and ML training"] -- "agents over" --> S
    O -- "spec 08 profiles" --> S
```

| Project | What it does | How it fits |
|---|---|---|
| [OAA](https://github.com/KellerKev/OAA) | Open specifications, test vectors and an offline verifier: evidence of what agents and gateways did | The formats the others implement; its spec 08 profiles SMCP |
| [SMCP](https://github.com/KellerKev/smcp) | Authenticated, encrypted tool calls between agents, tools and other agents | The channel Wolfgang, Zettelkasten memory and Rixi speak |
| [Wolfgang](https://github.com/KellerKev/wolfgang) | A security- and privacy-first agent harness | OAA's reference agent; remembers with Zettelkasten memory |
| [Zettelkasten memory](https://github.com/KellerKev/zettelkasten-memory) | Private, linked long-term memory for agents | Wolfgang's graph memory; one memory server for many agents over SMCP |
| **Rixi** (this repository) | An open platform for AI and ML training | Its agents work together over SMCP 4.0 |

## Contact and license

[MIT](LICENSE) © [Kevin Keller](https://kevinkeller.org). Contact: [kevinkeller.org/contact](https://kevinkeller.org/contact/).
