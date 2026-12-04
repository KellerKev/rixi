# rixi-sdk — Rixi from TypeScript / JavaScript

Run commands, move files and drive long-running processes on any rixi server, from Node 18+ with
no runtime dependencies (`fetch`, WebCrypto).

```ts
import { Client } from "rixi-sdk";

const box = new Client({ serverUrl: "https://box.example:9000", token: "…", aesKey: "…" });
await box.writeFile("main.py", "print(6 * 7)");
console.log((await box.exec("python3 main.py")).stdout);     // 42

const id = await box.spawn("npm run dev");                   // a background process
console.log(await box.output(id));
```

## Client

`new Client({serverUrl, token, aesKey, tlsCert})` connects to a rixi server.

| | |
|---|---|
| Commands | `exec`, `spawn`, `tasks`, `task`, `output`, `sendInput`, `restart`, `kill` |
| Files | `writeFile`, `readFile`, `readText`, `listFiles`, `deleteFile` |
| Previews | `openPreview`, `previews`, `closePreview` |
| Health | `health` |

With `aesKey`, every body is sealed with AES-256-GCM; with `tlsCert` (the PEM from a `rixi up`
profile's `tls_cert.pem`), the connection trusts that one certificate only (Node only).

Not in this SDK yet: shipping a Pixi project with its environment (`rixi run` / `start` in the
Python SDK and CLI) and the interactive terminal (`rixi shell`).

## Develop

```bash
npm install
npm test        # builds, then runs against a real rixi server (server/.pixi env, or RIXI_SERVER_PYTHON)
```
