"""SMCP (Secure MCP) protocol for rixi — client + server.

SMCP (github.com/KellerKev/smcp) is a WebSocket MCP variant with a Fernet-encrypted,
HMAC-signed envelope and a `handshake -> auth -> capability_discovery -> tool_invoke`
flow. This module lets rixi speak it in BOTH directions, so the agent's MCP interface
gains SMCP as a second protocol that interoperates with malgra (server) and wolfgang
(client). The wire format mirrors those reference implementations verbatim:

  master     = PBKDF2-HMAC-SHA256(secret_key, kdf_salt, 600000, 32)          (v3)
  cipher_key = HKDF-SHA256(master, info=b"malgra-tunnel-v3-cipher") -> Fernet
  mac_key    = HKDF-SHA256(master, info=b"malgra-tunnel-v3-mac")
  signature  = hex( HMAC-SHA256(mac_key, id + type + f"{secs}.0" + canonical(payload)) )
  envelope   = {id, type, timestamp: float(secs), payload, encrypted, signature}
  encrypted payload = {"encrypted_data": fernet.encrypt(json)}

Everything is import-guarded: when websockets / cryptography / pyjwt are missing,
HAS_SMCP is False and the client/server raise a clear error instead of crashing the host.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, Optional

log = logging.getLogger("rixi.smcp")

try:
    import websockets
    from cryptography.fernet import Fernet
    HAS_SMCP = True
except Exception:  # pragma: no cover - optional dependency
    HAS_SMCP = False

try:
    try:
        import smcp_v4 as _v4      # SMCP 4.0: the SMCP reference module, unchanged
    except ImportError:            # pragma: no cover - repo-root import layout
        from agent import smcp_v4 as _v4
except Exception:  # pragma: no cover - cryptography missing (HAS_SMCP is False then too)
    _v4 = None

try:
    import jwt as _jwt  # PyJWT, server-side only
    HAS_JWT = True
except Exception:  # pragma: no cover
    HAS_JWT = False

# v3 key derivation (matches malgra-tunnel/src/protocol.rs + docs/SMCP_PROTOCOL.md):
#   master     = PBKDF2-HMAC-SHA256(secret, kdf_salt, 600_000, 32)
#   cipher_key = HKDF-SHA256(master, salt=None, info="malgra-tunnel-v3-cipher", 32)  -> Fernet
#   mac_key    = HKDF-SHA256(master, salt=None, info="malgra-tunnel-v3-mac",    32)  -> HMAC key
# The signature is now payload-bound (id‖type‖ts‖canonical(payload)) — v3 requires it.
_PBKDF2_ITERS = 600_000
_DEFAULT_KDF_SALT = b"malgra-tunnel-v3"
_HKDF_INFO_CIPHER = b"malgra-tunnel-v3-cipher"
_HKDF_INFO_MAC = b"malgra-tunnel-v3-mac"
_HKDF_INFO_JWT = b"rixi-smcp-v3-jwt"
PROTOCOL_VERSION = "3.0"


def _protocol_major(version: str) -> str:
    """MAJOR component of a ``"<major>.<minor>"`` protocol version string.

    Version negotiation compares MAJOR only (docs/SMCP_PROTOCOL.md): a future
    ``3.x`` interoperates with ``3.0`` while a different major (``2.x``/``4.x``)
    is rejected."""
    return str(version).split(".", 1)[0].strip()


# ───────────────────────── crypto / envelope ──────────────────────────────
def _derive_keys(secret: str, kdf_salt: str = ""):
    """v3: derive (Fernet cipher, mac_key bytes) from the shared secret + per-deployment salt.
    Runs a 600k-iteration PBKDF2 — call ONCE per connection/startup, never per message."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    salt = kdf_salt.encode() if kdf_salt else _DEFAULT_KDF_SALT
    master = hashlib.pbkdf2_hmac("sha256", secret.encode(), salt, _PBKDF2_ITERS, dklen=32)
    cipher_key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_HKDF_INFO_CIPHER).derive(master)
    mac_key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_HKDF_INFO_MAC).derive(master)
    return Fernet(base64.urlsafe_b64encode(cipher_key)), mac_key


def _derive_jwt_secret(secret: str, kdf_salt: str = "") -> str:
    """Deterministic value derived from the shared channel secret.

    SECURITY: do NOT use this to sign session JWTs. Every client must hold the
    channel ``secret_key`` to use the encrypted transport, so a signing key
    derived from it can be recomputed by any client to forge a token and bypass
    the api_key gate (this server's only auth). The server signs with an
    independent secret (explicit ``jwt_secret`` or a random per-process key).
    Retained only so tests can assert such a forged token is rejected."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    salt = kdf_salt.encode() if kdf_salt else _DEFAULT_KDF_SALT
    master = hashlib.pbkdf2_hmac("sha256", secret.encode(), salt, _PBKDF2_ITERS, dklen=32)
    jwt_key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_HKDF_INFO_JWT).derive(master)
    return base64.urlsafe_b64encode(jwt_key).decode()


def _canonical(payload) -> str:
    """Canonical JSON of the payload for signing: sorted keys, compact separators (matches serde_json)."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _sign(mac_key: bytes, mid: str, mtype: str, ts_str: str, payload_canon: str) -> str:
    return hmac.new(mac_key, (mid + mtype + ts_str + payload_canon).encode(), hashlib.sha256).hexdigest()


def _envelope(mac_key: bytes, fernet, mtype: str, payload: dict, encrypt: bool) -> dict:
    mid, secs = str(uuid.uuid4()), int(time.time())
    pf = {"encrypted_data": fernet.encrypt(json.dumps(payload).encode()).decode()} if encrypt else payload
    return {"id": mid, "type": mtype, "timestamp": float(secs),
            "payload": pf, "encrypted": encrypt, "signature": _sign(mac_key, mid, mtype, f"{secs}.0", _canonical(pf))}


def _decrypt(fernet, resp: dict):
    if resp.get("encrypted"):
        return json.loads(fernet.decrypt(resp["payload"]["encrypted_data"].encode()))
    return resp.get("payload")


# How far a message's (signed) timestamp may be from now, and so how long its id is remembered:
# a message is accepted once, while it is fresh. Without this a recorded frame — a write_file,
# say — could be sent again on a new connection for as long as the token inside it lives.
FRESH_S = 120.0
_MAX_SEEN = 200_000


class _Seen:
    """Message ids accepted within the freshness window."""

    def __init__(self, window: float = FRESH_S) -> None:
        self.window = window
        self._ids: Dict[str, float] = {}

    def fresh(self, msg: dict, now: Optional[float] = None) -> Optional[str]:
        """None when the message is fresh and new (and remembers it), else why it is not."""
        now = time.time() if now is None else now
        try:
            ts = float(msg.get("timestamp"))
        except (TypeError, ValueError):
            return "message has no timestamp"
        if abs(now - ts) > self.window:
            return "message is not fresh (check the clocks on both sides)"
        mid = str(msg.get("id") or "")
        if not mid:
            return "message has no id"
        if len(self._ids) >= _MAX_SEEN or (self._ids and len(self._ids) % 1024 == 0):
            self._ids = {k: t for k, t in self._ids.items() if now - t <= self.window}
            if len(self._ids) >= _MAX_SEEN:
                return "too many messages"          # never forgets one that is still fresh
        if mid in self._ids:
            return "message was already received"
        self._ids[mid] = ts
        return None


def _verify_signature(mac_key: bytes, msg: dict) -> bool:
    """Recompute and constant-time-compare the payload-bound envelope signature."""
    try:
        secs = int(float(msg.get("timestamp", 0)))
        expected = _sign(mac_key, str(msg.get("id", "")), str(msg.get("type", "")),
                         f"{secs}.0", _canonical(msg.get("payload")))
        return hmac.compare_digest(expected, str(msg.get("signature", "")))
    except Exception:
        return False


# ───────────────────────────── client ─────────────────────────────────────
class SMCPConfig:
    """Plain config bag (mirrors the canonical SMCPConfig surface)."""

    def __init__(self) -> None:
        self.server_url: str = ""
        self.api_key: str = ""
        self.secret_key: str = ""
        self.kdf_salt: str = ""     # v3 per-deployment KDF salt (must match the server's kdf_salt)
        self.jwt_secret: str = ""   # server-side only; accepted but unused by the client
        self.node_id: str = ""
        self.mode: str = ""
        self.ca_cert: str = ""      # for a wss:// server: trust this CA/certificate (PEM file)
        # SMCP 4.0: the server's identity key (hex); set, the client speaks 4.0 only and accepts
        # no other key. identity_key is this client's own key file (made on first use), which a
        # server can register.
        self.server_key: str = ""
        self.identity_key: str = ""


class SMCPClient:
    """Canonical SMCP WebSocket client (Fernet + HMAC envelope)."""

    def __init__(self, config: SMCPConfig) -> None:
        self.config = config
        self.capabilities: dict = {}
        self._ws = None
        self._token = None
        self._fernet = None
        self._mac_key = b""
        self._seen = _Seen()
        self._session = None        # SMCP 4.0 session
        self._hs = None

    async def _rt4(self, mtype: str, payload: dict) -> tuple:
        """SMCP 4.0: seal, send, open the answer in its place: (type, payload)."""
        if self._session.send_seq == 0:
            payload = dict(payload, **self._hs.proof(self._session))
        sent = self._session.wrap(mtype, payload)
        await self._ws.send(json.dumps(sent))
        resp = json.loads(await self._ws.recv())
        if isinstance(resp, dict) and resp.get("encrypted") is False:
            err = (resp.get("payload") or {}).get("error") if isinstance(resp.get("payload"), dict) else None
            raise RuntimeError(f"smcp: the server refused the message: {err}")
        try:
            _, rtype, out = self._session.unwrap(resp)
        except _v4.V4Error as e:
            raise RuntimeError(f"smcp: server reply refused: {e}") from e
        if out.get("request_id") not in (None, "", sent["id"]):
            raise RuntimeError("smcp: the reply answers another request")
        return rtype, out

    async def _connect_v4(self, url: str, tls: dict) -> None:
        ident = getattr(self.config, "identity_key", "")
        hs = _v4.ClientHandshake(self.config.node_id or "rixi",
                                 identity=_v4.load_or_create_identity(os.path.expanduser(ident)) if ident else None)
        self._ws = await websockets.connect(url, **tls)
        await self._ws.send(json.dumps(_v4.plain_envelope("handshake", hs.hello())))
        reply = json.loads(await self._ws.recv())
        if not isinstance(reply, dict) or reply.get("type") != "handshake":
            err = (reply.get("payload") or {}).get("error") if isinstance(reply, dict) and isinstance(reply.get("payload"), dict) else reply
            raise RuntimeError(f"smcp: the server did not accept SMCP 4.0: {err}")
        try:
            self._session = hs.finish(reply.get("payload") or {}, pinned_server_keys=[self.config.server_key])
        except _v4.V4Error as e:
            raise RuntimeError(f"smcp: {e}") from e
        self._hs = hs
        rtype, auth = await self._rt4("auth", {"api_key": self.config.api_key} if self.config.api_key else {})
        if rtype != "auth" or auth.get("status") != "success":
            raise RuntimeError(f"smcp auth failed: {auth.get('error') or auth}")
        self._token = auth.get("token")
        _, caps = await self._rt4("capability_discovery", {"token": self._token})
        self.capabilities = caps.get("capabilities", {}) if isinstance(caps, dict) else {}

    async def _rt(self, msg: dict, expect: Optional[str] = None) -> dict:
        await self._ws.send(json.dumps(msg))
        resp = json.loads(await self._ws.recv())
        # Mutual auth: every server reply must carry a valid payload-bound signature.
        if self._mac_key and not _verify_signature(self._mac_key, resp):
            raise RuntimeError("smcp: server message signature invalid (mutual auth failed)")
        # … and be a reply made now, not an earlier (validly signed) one played back
        stale = self._seen.fresh(resp)
        if stale:
            raise RuntimeError(f"smcp: server reply refused: {stale}")
        if expect and resp.get("type") not in (expect, "error"):
            raise RuntimeError(f"smcp: expected a {expect} reply, got {resp.get('type')!r}")
        # … and the answer to THIS request, when the server says which one it answers (a rixi
        # server does; one that does not is still held to the checks above)
        try:
            inner = _decrypt(self._fernet, resp) if self._fernet is not None else resp.get("payload")
        except Exception:
            inner = None
        if isinstance(inner, dict) and inner.get("request_id") not in (None, "", msg.get("id")):
            raise RuntimeError("smcp: the reply answers another request")
        return resp

    async def connect(self) -> None:
        if not HAS_SMCP:
            raise RuntimeError("smcp client requires websockets + cryptography")
        secret = self.config.secret_key
        url = self.config.server_url
        if not url:
            raise RuntimeError("smcp requires a server url (ws://…)")
        tls = {}
        ca = getattr(self.config, "ca_cert", "")
        if url.startswith("wss://") and ca:
            import ssl
            tls = {"ssl": ssl.create_default_context(cafile=ca)}
        if getattr(self.config, "server_key", ""):
            return await self._connect_v4(url, tls)        # a pinned server key: 4.0 only
        if not secret:
            raise RuntimeError("smcp requires secret_key (version 3), or server_key (SMCP 4.0)")
        self._fernet, self._mac_key = _derive_keys(secret, getattr(self.config, "kdf_salt", ""))
        f, mk = self._fernet, lambda t, p, e: _envelope(self._mac_key, self._fernet, t, p, e)
        self._ws = await websockets.connect(url, **tls)

        # malgra's v3 server requires a non-empty handshake nonce (mutual-auth challenge it echoes back).
        nonce = uuid.uuid4().hex
        r = await self._rt(mk("handshake", {"client_id": self.config.node_id or "rixi",
                                             "protocol_version": PROTOCOL_VERSION,
                                             "nonce": nonce}, False))
        if r.get("type") != "handshake":
            raise RuntimeError(f"smcp handshake failed: {r}")
        # Mutual auth: confirm the server echoed our fresh nonce (rejects replayed/forged handshakes).
        hs = _decrypt(f, r)
        if not isinstance(hs, dict) or hs.get("client_nonce") != nonce:
            raise RuntimeError("smcp: server did not echo our handshake nonce (possible MITM/replay)")

        auth = _decrypt(f, await self._rt(mk("auth", {"api_key": self.config.api_key or ""}, True)))
        if not isinstance(auth, dict) or auth.get("status") != "success":
            raise RuntimeError(f"smcp auth failed: {auth}")
        self._token = auth.get("token")

        caps = _decrypt(f, await self._rt(mk("capability_discovery", {"token": self._token}, True)))
        self.capabilities = (caps or {}).get("capabilities", {}) if isinstance(caps, dict) else {}

    async def invoke_tool(self, tool_name: str, **params) -> Any:
        if self._ws is None:
            raise RuntimeError("smcp client not connected")
        if self._session is not None:
            rtype, out = await self._rt4("tool_invoke", {"token": self._token, "tool_name": tool_name,
                                                          "parameters": params})
            if rtype == "error":
                raise RuntimeError(f"smcp tool error: {out.get('error')}")
            return out.get("result")
        msg = _envelope(self._mac_key, self._fernet, "tool_invoke",
                        {"token": self._token, "tool_name": tool_name, "parameters": params}, True)
        resp = await self._rt(msg, expect="tool_response")
        if resp.get("type") == "error":
            err = _decrypt(self._fernet, resp)
            detail = err.get("error") if isinstance(err, dict) else err
            raise RuntimeError(f"smcp tool error: {detail}")
        out = _decrypt(self._fernet, resp)
        if isinstance(out, dict) and out.get("tool_name") not in (None, tool_name):
            # the answer to another tool's call, however validly signed, is not this one's
            raise RuntimeError(f"smcp: reply is for tool {out.get('tool_name')!r}, "
                               f"not {tool_name!r}")
        return out.get("result") if isinstance(out, dict) else out

    async def federated_forward(self, target_node: str, task: dict, client_jwt: Optional[str] = None, *,
                                node_id: str = "", hmac_secret: Optional[str] = None,
                                private_key_pem: Any = None, context: Any = None,
                                scope: Optional[dict] = None, ttl: Optional[float] = None,
                                inbox: Any = None, reply_until: Optional[float] = None,
                                reply_modes=("pull",)) -> Any:
        """Sender side of A2A federation: forward a client-authorized ``task`` to a
        downstream federation node over this connection. Runs the ECDH key
        exchange, signs a delegation link and a forwarding proof (PS256 when a
        private key is given, else HMAC), GCM-encrypts the request, and invokes
        ``federated_forward`` on the peer. Returns the peer's result.

        ``scope`` narrows what the peer may do ({"permissions": [...], "tools": [...]}),
        ``ttl`` shortens how long; pass the ``context`` a forwarded request arrived with
        (``metadata["delegation_context"]`` in a federation dispatch) to delegate further.

        With an ``inbox`` (a ``ResultInbox``, e.g. the local server's ``federation_results``) the
        request asks for results (§9): fetch them with :meth:`federated_poll_results`."""
        try:
            from smcp_federation import forward_request
        except ImportError:  # pragma: no cover - repo-root import layout
            from agent.smcp_federation import forward_request

        me = node_id or self.config.node_id or "rixi"
        return await forward_request(self.invoke_tool, me, target_node, task, client_jwt,
                                     hmac_secret=hmac_secret, private_key_pem=private_key_pem,
                                     context=context, scope=scope, ttl=ttl, inbox=inbox,
                                     reply_until=reply_until, reply_modes=reply_modes)

    async def federated_poll_results(self, target_node: str, ticket: str, inbox: Any, *,
                                     node_id: str = "", wait: float = 0.0) -> list:
        """Fetch the results of a task forwarded to ``target_node`` (this connection's peer) with
        a reply ticket (§9); returns the new, checked ones."""
        try:
            from smcp_federation import poll_results
        except ImportError:  # pragma: no cover - repo-root import layout
            from agent.smcp_federation import poll_results
        me = node_id or self.config.node_id or "rixi"
        return await poll_results(self.invoke_tool, me, target_node, ticket, inbox, wait=wait)

    async def federated_push_results(self, outbox: Any, ticket: str, *, node_id: str = "") -> Optional[int]:
        """Push a ticket's results to the node that sent the task (this connection's peer) (§9)."""
        try:
            from smcp_federation import push_results
        except ImportError:  # pragma: no cover - repo-root import layout
            from agent.smcp_federation import push_results
        me = node_id or self.config.node_id or "rixi"
        return await push_results(self.invoke_tool, me, outbox, ticket)

    async def disconnect(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            finally:
                self._ws = None


# ───────────────────────────── server ─────────────────────────────────────
# A tool is: name -> {"description": str, "parameters": <json-schema props>, "handler": callable}
# handler(params: dict) -> result (sync or async).
Tool = Dict[str, Any]
ToolHandler = Callable[[Dict[str, Any]], Any]


class SMCPToolServer:
    """Serves a tool registry over the SMCP protocol (Fernet + HMAC + JWT sessions).

    Mirrors malgra's reference server: handshake -> auth(api_key -> JWT) ->
    capability_discovery -> tool_invoke, so any SMCP client (wolfgang, malgra's probe)
    can discover and invoke the tools.
    """

    def __init__(self, tools: Dict[str, Tool], *, secret_key: str,
                 kdf_salt: str = "",
                 jwt_secret: str = "", node_id: str = "rixi",
                 api_key: Optional[str] = None,
                 api_keys: Optional[Dict[str, str]] = None,
                 default_agent: str = "rixi-client",
                 allow_open: bool = False,
                 federation_enabled: bool = False,
                 federation_hmac_secret: str = "",
                 federation_issuer_pem: Any = None,
                 federation_peer_keys: Optional[Dict[str, Any]] = None,
                 federation_strict: bool = False,
                 federation_require_chain: bool = False,
                 federation_dispatch: Optional[Callable[[dict, Optional[str], dict], Any]] = None,
                 federation_proof_key_pem: Any = None,
                 federation_results: Any = None,
                 identity_key: str = "",
                 client_keys: Optional[Dict[str, Any]] = None,
                 require_client_key: bool = False,
                 v4_only: bool = False) -> None:
        if not HAS_SMCP:
            raise RuntimeError("smcp server requires websockets + cryptography")
        if not HAS_JWT:
            raise RuntimeError("smcp server requires pyjwt")
        # SMCP 4.0 (identity_key: this node's Ed25519 key file, made on first use) is answered next
        # to version 3; v4_only refuses version 3 and then needs no secret_key.
        if v4_only and not identity_key:
            raise RuntimeError("an SMCP 4.0-only server needs an identity_key")
        if not secret_key and not v4_only:
            raise RuntimeError("smcp server requires a secret_key (or identity_key with v4_only)")
        if v4_only and not secret_key:
            secret_key = secrets.token_urlsafe(32)      # version 3 keys nobody knows
        # The JWT signing key must be INDEPENDENT of the channel secret: every
        # client holds secret_key to use the channel, so deriving the signing
        # key from it would let any client forge a session token and bypass the
        # api_key gate. Use an explicit jwt_secret when set (stable across
        # restarts/replicas); otherwise a random per-process key.
        if not jwt_secret:
            jwt_secret = secrets.token_urlsafe(32)
        # Refuse to run unauthenticated unless the operator explicitly opts in.
        if not api_key and not api_keys and not allow_open:
            raise RuntimeError(
                "smcp server has no api_key/api_keys configured; pass allow_open=True "
                "(CLI: --allow-open) to intentionally accept any client (dev only)")
        self.tools = tools
        self.secret_key = secret_key
        self.jwt_secret = jwt_secret
        self.node_id = node_id
        self.api_key = api_key
        self.api_keys = api_keys or {}
        self.default_agent = default_agent
        self.allow_open = allow_open
        self._fernet, self._mac_key = _derive_keys(secret_key, kdf_salt)
        self.identity = _v4.load_or_create_identity(os.path.expanduser(identity_key)) if identity_key else None
        self.v4_only = v4_only
        # {agent_id: [keys]}: that agent must prove one of its keys; a client proving a listed
        # key with no api_key is that agent
        self.client_keys = {a: [str(k).lower() for k in (ks if isinstance(ks, (list, tuple)) else [ks])]
                            for a, ks in (client_keys or {}).items()}
        self.require_client_key = require_client_key

        # A2A federation (off by default). When enabled, the server accepts
        # federated_key_exchange / federated_forward (invoked as tool_invoke per
        # the SMCP A2A spec) so rixi can be a federation peer like malgra. The
        # HMAC proof-fallback secret defaults to the (independent) jwt_secret;
        # set federation_hmac_secret to share one across a federation.
        self.federation_enabled = federation_enabled
        # Never the session-token key: whoever is given the federation secret could then sign
        # session tokens and skip the api_key gate. Unset, it is a key nobody else has (so only
        # registered peer keys verify).
        self._fed_hmac_secret = federation_hmac_secret or secrets.token_urlsafe(32)
        if federation_enabled and node_id == "rixi":
            # a proof names the node it is for; two nodes left at the default would accept
            # each other's
            raise RuntimeError("federation needs a node_id of this node's own (not the "
                               "default 'rixi')")
        self._seen = _Seen()
        self._fed_nonces: Dict[str, float] = {}     # proof nonces, across all connections
        self._fed_issuer_pem = federation_issuer_pem
        self._fed_peer_keys = federation_peer_keys or {}
        self._fed_strict = federation_strict
        self._fed_dispatch = federation_dispatch
        self._fed_require_chain = federation_require_chain
        # §9, shared by every connection: results of tasks forwarded to this node (signed with
        # the key this node signs its proofs with) and of tasks it forwarded (pushed back here).
        self.federation_outbox = None
        self.federation_results = federation_results
        if federation_enabled:
            try:
                from smcp_federation import ProofValidator, ResultInbox, ResultOutbox
            except ImportError:  # pragma: no cover - repo-root import layout
                from agent.smcp_federation import ProofValidator, ResultInbox, ResultOutbox
            self.federation_outbox = ResultOutbox(
                node_id, hmac_secret=None if federation_proof_key_pem else self._fed_hmac_secret,
                private_key_pem=federation_proof_key_pem)
            if self.federation_results is None:
                validator = ProofValidator(node_id, self._fed_hmac_secret, federation_strict)
                for nid, pem in self._fed_peer_keys.items():
                    validator.register_peer_public_key(nid, pem)
                self.federation_results = ResultInbox(node_id, validator)

    def post_result(self, ticket: str, status: str, *, result: Any = None,
                    note: Optional[str] = None) -> Optional[dict]:
        """Report on a forwarded task that came with a reply ticket (§9): ``status`` is one of
        accepted, running, done, failed, rejected, cancelled, expired. A federation dispatch
        that sets ``metadata["reply_pending"]`` reports this way as the task goes on."""
        if self.federation_outbox is None:
            raise RuntimeError("federation is not enabled on this server")
        return self.federation_outbox.post(ticket, status, result=result, note=note)

    def _new_fed_receiver(self):
        """Build fresh per-connection federation state (ECDH sessions + nonce
        cache are scoped to one connection, matching malgra's ConnState)."""
        try:
            from smcp_federation import FederationReceiver
        except ImportError:  # pragma: no cover - repo-root import layout
            from agent.smcp_federation import FederationReceiver

        receiver = FederationReceiver(
            self.node_id, self._fed_hmac_secret,
            issuer_pem=self._fed_issuer_pem,
            strict_asymmetric=self._fed_strict,
            dispatch=self._fed_dispatch,
            seen_nonces=self._fed_nonces,       # one proof, once — on whichever connection
            require_delegation_chain=self._fed_require_chain,
            outbox=self.federation_outbox,
            inbox=self.federation_results,
        )
        for nid, pem in self._fed_peer_keys.items():
            receiver.register_peer_public_key(nid, pem)
        return receiver

    # -- helpers ----------------------------------------------------------
    def capabilities(self) -> Dict[str, Any]:
        return {
            name: {
                "name": name,
                "description": t.get("description", ""),
                "parameters": t.get("parameters", {}),
                "auth_required": True,
            }
            for name, t in self.tools.items()
        } | (self._federation_capabilities() if self.federation_enabled else {})

    @staticmethod
    def _federation_capabilities() -> Dict[str, Any]:
        """The federation verbs this node answers (a sender learns from federated_result_poll
        being listed that it may ask for results, A2A spec §9.1)."""
        verbs = {
            "federated_key_exchange": "ECDH ephemeral key exchange for forward-secret sessions",
            "federated_forward": "A token-authorized request forwarded by another node",
            "federated_result_poll": "Results of a task forwarded to this node, for the node that sent it (§9)",
            "federated_result": "Results pushed back by a node this one forwarded a task to (§9)",
        }
        return {name: {"name": name, "description": d, "auth_required": True,
                       "parameters": ({"peer_node": {"type": "string"}, "peer_pub_hex": {"type": "string"}}
                                      if name == "federated_key_exchange" else
                                      {"from_node": {"type": "string"},
                                       "encrypted_request": {"type": "object"}})}
                for name, d in verbs.items()}

    def _resolve_agent(self, provided: str) -> Optional[str]:
        # Open dev mode only when explicitly enabled and no keys are configured.
        if self.allow_open and not self.api_keys and not self.api_key:
            return self.default_agent
        for agent_id, key in self.api_keys.items():
            if hmac.compare_digest(provided.encode(), str(key).encode()):
                return agent_id
        if self.api_key and hmac.compare_digest(provided.encode(), self.api_key.encode()):
            return self.default_agent
        return None

    def _issue_token(self, client_id: str) -> str:
        now = int(time.time())
        claims = {"client_id": client_id,
                  "permissions": ["tool_invoke", "discovery"],
                  "exp": now + 3600, "iat": now}
        return _jwt.encode(claims, self.jwt_secret, algorithm="HS256")

    def _valid_token(self, token: str) -> bool:
        try:
            _jwt.decode(token, self.jwt_secret, algorithms=["HS256"])
            return True
        except Exception:
            return False

    def _reply(self, mtype: str, payload: dict, encrypt: bool = True) -> dict:
        return _envelope(self._mac_key, self._fernet, mtype, payload, encrypt)

    def _error(self, detail: str) -> dict:
        return self._reply("error", {"error": detail}, True)

    async def handle_message(self, raw: dict, fed=None) -> Optional[dict]:
        """Process one inbound envelope, return the response envelope (or None).

        ``fed`` is the per-connection FederationReceiver (created by
        _conn_handler); when federation is enabled it carries the connection's
        ECDH sessions and proof-nonce cache."""
        # Every answer names the request it answers (inside the signed, sealed payload), so a
        # client can tell it from an answer to some other request.
        rid = str(raw.get("id") or "")

        def reply(mtype: str, payload: dict, encrypt: bool = True) -> dict:
            return self._reply(mtype, {**payload, "request_id": rid}, encrypt)

        def error(detail: str) -> dict:
            return self._reply("error", {"error": detail, "request_id": rid}, True)

        if not _verify_signature(self._mac_key, raw):
            return error("invalid signature")
        stale = self._seen.fresh(raw)
        if stale:
            return error(stale)

        mtype = raw.get("type")
        try:
            inner = _decrypt(self._fernet, raw) if raw.get("encrypted") else (raw.get("payload") or {})
        except Exception:
            return error("could not decrypt payload")
        if not isinstance(inner, dict):
            inner = {}

        if mtype == "handshake":
            # Version negotiation by MAJOR component: reject a genuinely incompatible peer
            # (2.x/4.x) rather than silently accepting it. A future 3.x still interoperates.
            client_version = str(inner.get("protocol_version", PROTOCOL_VERSION))
            if _protocol_major(client_version) != _protocol_major(PROTOCOL_VERSION):
                return error(
                    f"unsupported protocol version {client_version!r} "
                    f"(server requires major {_protocol_major(PROTOCOL_VERSION)})")
            # Mutual auth: echo the client's nonce so it can confirm the server holds the shared secret
            # and is answering THIS handshake (not a replay).
            return reply("handshake", {
                "node_id": self.node_id,
                "protocol_version": PROTOCOL_VERSION,
                "capabilities_count": len(self.tools),
                "encryption_enabled": True,
                "client_nonce": str(inner.get("nonce", "")),
            }, encrypt=False)

        return await self._dispatch(mtype, inner, rid, fed, reply, error)

    async def _dispatch(self, mtype, inner: dict, rid: str, fed, reply, error, *, conn_key=None, v4=False):
        """The handlers both versions share. `reply`/`error` build the answer for the version."""
        if mtype == "auth":
            provided = str(inner.get("api_key", ""))
            if v4 and not provided and conn_key:
                agent = next((a for a, ks in self.client_keys.items() if conn_key in ks), None)
            else:
                agent = self._resolve_agent(provided)
            if agent is None:
                return error("Authentication failed")
            if agent in self.client_keys and not (v4 and conn_key in self.client_keys[agent]):
                return error("this agent must prove its registered key (SMCP 4.0)")
            return reply("auth", {"status": "success",
                                        "token": self._issue_token(agent),
                                        "expires_in": 3600})

        if mtype == "capability_discovery":
            if not self._valid_token(str(inner.get("token", ""))):
                return error("Unauthorized")
            return reply("capability_discovery", {"capabilities": self.capabilities()})

        if mtype == "tool_invoke":
            if not self._valid_token(str(inner.get("token", ""))):
                return error("Unauthorized")
            name = str(inner.get("tool_name", ""))
            params = inner.get("parameters", {})

            # A2A federation verbs (invoked as tool_invoke per the SMCP A2A spec),
            # handled before normal tool dispatch when federation is enabled.
            if name in ("federated_key_exchange", "federated_forward",
                        "federated_result_poll", "federated_result"):
                if not self.federation_enabled or fed is None:
                    return error("federation not enabled on this node")
                p = params if isinstance(params, dict) else {}
                try:
                    if name == "federated_key_exchange":
                        result = fed.key_exchange(p)
                    elif name == "federated_forward":
                        result = fed.forward(p)
                    elif name == "federated_result_poll":
                        result = await fed.result_poll_async(p)
                    else:
                        result = fed.result_push(p)
                    return reply("tool_response", {"tool_name": name, "result": result, "status": "success"})
                except Exception as e:  # noqa: BLE001 - report federation failures over the wire
                    return error(f"federation error: {e}")

            tool = self.tools.get(name)
            if tool is None:
                return error(f"unknown tool '{name}'")
            try:
                handler: ToolHandler = tool["handler"]
                result = handler(params if isinstance(params, dict) else {})
                if hasattr(result, "__await__"):
                    result = await result  # type: ignore[assignment]
                return reply("tool_response", {"tool_name": name, "result": result, "status": "success"})
            except Exception as e:  # noqa: BLE001 - report tool failures over the wire
                return error(f"Tool execution failed: {e}")

        return error(f"unsupported message type: {mtype}")

    async def _conn_handler(self, ws):
        # Per-connection federation state (ECDH sessions + proof-nonce cache).
        fed = self._new_fed_receiver() if self.federation_enabled else None
        session = None                     # SMCP 4.0, once the client asked for it
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except Exception:
                await ws.send(json.dumps(self._error("invalid json")))
                continue
            if session is not None:
                resp = await self._handle_v4(session, msg, fed)
                if resp is None:           # refused: the session lost its place
                    await ws.close(code=1008, reason="SMCP 4.0 message refused")
                    return
                await ws.send(json.dumps(resp[0]))
                if resp[1]:
                    await ws.close(code=1008, reason="SMCP 4.0 message refused")
                    return
                continue
            if _v4 is not None and _v4.is_v4_hello(msg):
                if self.identity is None:
                    await ws.send(json.dumps(_v4.plain_envelope("error", {"error": "This node does not speak SMCP 4.0"})))
                    continue
                try:
                    answer, session = _v4.server_answer(self.identity, self.node_id, msg.get("payload"))
                except _v4.V4Error as e:
                    await ws.send(json.dumps(_v4.plain_envelope("error", {"error": f"Handshake refused: {e}"})))
                    continue
                answer["request_id"] = str(msg.get("id") or "")
                await ws.send(json.dumps(_v4.plain_envelope("handshake", answer)))
                continue
            if self.v4_only:
                await ws.send(json.dumps(_v4.plain_envelope("error", {"error": "This node requires SMCP 4.0"})))
                await ws.close(code=1008, reason="SMCP 4.0 required")
                return
            resp = await self.handle_message(msg, fed=fed)
            if resp is not None:
                await ws.send(json.dumps(resp))

    async def _handle_v4(self, session, msg: dict, fed):
        """One SMCP 4.0 message: (envelope to send, close afterwards)."""
        try:
            rid, mtype, inner = session.unwrap(msg)
            inner = session.verify_client(inner, require=self.require_client_key)
        except _v4.V4Error as e:
            return _v4.plain_envelope("error", {"error": str(e)}), True
        if mtype == "handshake":
            return session.wrap("error", {"error": "Handshake already complete", "request_id": rid}), False

        def reply(t: str, payload: dict, encrypt: bool = True):
            return session.wrap(t, {**payload, "request_id": rid})

        def error(detail: str):
            return session.wrap("error", {"error": detail, "request_id": rid})

        return await self._dispatch(mtype, inner, rid, fed, reply, error, conn_key=session.client_key, v4=True), False

    async def serve(self, host: str = "127.0.0.1", port: int = 8770, ssl=None):
        """Start the WebSocket server (returns the server object; caller awaits it). With an
        `ssl` context it serves wss://: the envelope proves who sent a message and hides its
        payload, TLS keeps the connection itself from being read or steered."""
        log.info("SMCP server listening on %s://%s:%d with %d tools", "wss" if ssl else "ws",
                 host, port, len(self.tools))
        return await websockets.serve(self._conn_handler, host, port, ssl=ssl)
