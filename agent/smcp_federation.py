"""Self-contained SMCP A2A federation port for rixi.

This is the Python counterpart to malgra's ``crates/malgra-tunnel/src/federation.rs``
and SMCP's ``smcp_federated_auth.py`` — the interoperable primitives that let a
rixi node participate in an SMCP federation as a full peer (send *and* receive):

  * forwarding-proof canonicalization + signing/verification (HMAC "HS256" and
    RSA-PSS "PS256", salt=32 per RFC 7518, with algorithm pinning),
  * forward-secret ECDH (P-256) session-key derivation bound to the exchange
    transcript,
  * AES-256-GCM session encryption with the ``session_id`` bound as AAD,
  * RS256 federation client-token verification (issuer/audience pinned).
  * delegation chains (spec §6): one signed link per hop, each only narrowing
    permissions, tools, hop budget and lifetime; the receiver verifies the chain
    and runs the task inside the narrowed scope.
  * results back to the sender (spec §9): a reply ticket bound to the forwarding
    proof, numbered result messages signed by the worker, fetched by the sender
    (``federated_result_poll``) or pushed by the worker (``federated_result``).

The cross-language contract is ``smcp/tests/federation_conformance_vectors.json``;
``agent/tests/test_smcp_federation.py`` asserts byte-for-byte agreement with it.

Federation verbs travel over the normal SMCP ``tool_invoke`` channel as the tool
names ``federated_key_exchange`` (ECDH setup), ``federated_forward`` (a
token-authorized cross-node request), ``federated_result_poll`` and
``federated_result`` (§9), as the SMCP A2A spec names them.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

# Federation-wide issuer/audience binding. A client token minted by the same
# signer for a *different* service cannot be replayed into the federation.
FEDERATION_ISSUER = "smcp-federation"
FEDERATION_AUDIENCE = "smcp-federation"

_ENC = serialization.Encoding.X962
_FMT = serialization.PublicFormat.UncompressedPoint


# ───────────────────────── proof canonicalization + signing ────────────────
def canonical_proof(proof: dict) -> str:
    """Canonical bytes of a forwarding-proof object: sorted keys, compact
    separators — identical to serde_json's compact output over a sorted map and
    to ``json.dumps(proof, sort_keys=True, separators=(",", ":"))``."""
    return json.dumps(proof, sort_keys=True, separators=(",", ":"))


def hmac_sign_proof(secret: str, canonical: str) -> str:
    return hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()


def hmac_verify_proof(secret: str, canonical: str, signature_hex: str) -> bool:
    try:
        return hmac.compare_digest(hmac_sign_proof(secret, canonical), signature_hex)
    except Exception:
        return False


def _load_private(pem) -> Any:
    return serialization.load_pem_private_key(pem.encode() if isinstance(pem, str) else pem, password=None)


def _load_public(pem) -> Any:
    return serialization.load_pem_public_key(pem.encode() if isinstance(pem, str) else pem)


def sign_ps256_proof(private_key_pem, canonical: str) -> str:
    """Sign a canonical proof with RSA-PSS (PS256, salt length = 32 per RFC 7518),
    hex-encoded. Peers verify with :func:`verify_ps256_proof`."""
    key = _load_private(private_key_pem)
    sig = key.sign(
        canonical.encode(),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256.digest_size),
        hashes.SHA256(),
    )
    return sig.hex()


def verify_ps256_proof(public_key_pem, canonical: str, signature_hex: str) -> bool:
    try:
        pub = _load_public(public_key_pem)
        pub.verify(
            bytes.fromhex(signature_hex),
            canonical.encode(),
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH),
            hashes.SHA256(),
        )
        return True
    except (InvalidSignature, ValueError):
        return False


# ───────────────────────── forward-secret ECDH (P-256) ─────────────────────
def _pub_bytes(public_key) -> bytes:
    return public_key.public_bytes(encoding=_ENC, format=_FMT)


def derive_ecdh_session(my_private, peer_pub_bytes: bytes, node_id: str, peer_node_id: str) -> bytes:
    """Derive a 32-byte forward-secret session key from a P-256 ECDH exchange:
    HKDF-SHA256 over the shared secret, salt bound to the transcript (SHA-256 of
    the two ephemeral public keys, sorted) and ``info`` = the sorted node pair."""
    peer_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), peer_pub_bytes)
    shared = my_private.exchange(ec.ECDH(), peer_pub)
    my_pub_bytes = _pub_bytes(my_private.public_key())
    transcript = b"".join(sorted([my_pub_bytes, peer_pub_bytes]))
    salt = hashlib.sha256(transcript).digest()
    node_a, node_b = sorted([node_id, peer_node_id])
    info = f"smcp-ecdh-session:{node_a}:{node_b}".encode()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(shared)


def perform_ecdh_exchange(peer_pub_hex: str, node_id: str, peer_node_id: str) -> tuple[str, bytes]:
    """Receiver side: given the peer's ephemeral public key (hex, SEC1/X9.62),
    generate our own ephemeral keypair, derive + return ``(our_pub_hex, key)``.
    The ephemeral private key is dropped here (forward secrecy)."""
    ephemeral = ec.generate_private_key(ec.SECP256R1())
    key = derive_ecdh_session(ephemeral, bytes.fromhex(peer_pub_hex), node_id, peer_node_id)
    return _pub_bytes(ephemeral.public_key()).hex(), key


def initiator_ecdh_start() -> tuple[Any, str]:
    """Initiator side, start step: generate an ephemeral keypair, returning
    ``(ephemeral_private, my_pub_hex)``. Send ``my_pub_hex`` to the peer's
    ``federated_key_exchange``; keep the private object for the finish step."""
    ephemeral = ec.generate_private_key(ec.SECP256R1())
    return ephemeral, _pub_bytes(ephemeral.public_key()).hex()


def initiator_ecdh_finish(ephemeral_private, peer_pub_hex: str, node_id: str, peer_node_id: str) -> bytes:
    return derive_ecdh_session(ephemeral_private, bytes.fromhex(peer_pub_hex), node_id, peer_node_id)


def session_id_for(node_id: str, peer_node_id: str) -> str:
    a, b = sorted([node_id, peer_node_id])
    return f"{a}:{b}"


# ───────────────────────── AES-256-GCM session encryption ──────────────────
def encrypt_session(key: bytes, nonce: bytes, plaintext: bytes, session_id: str) -> tuple[str, str]:
    """AES-256-GCM encrypt, binding ``session_id`` as AAD. Returns (ct_hex, tag_hex)."""
    cipher = Cipher(algorithms.AES(key), modes.GCM(nonce))
    enc = cipher.encryptor()
    enc.authenticate_additional_data(session_id.encode())
    ct = enc.update(plaintext) + enc.finalize()
    return ct.hex(), enc.tag.hex()


def decrypt_session(key: bytes, nonce: bytes, ciphertext: bytes, tag: bytes, session_id: str) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.GCM(nonce, tag))
    dec = cipher.decryptor()
    dec.authenticate_additional_data(session_id.encode())
    return dec.update(ciphertext) + dec.finalize()


def decrypt_request(key: bytes, session_id: str, enc: dict) -> Any:
    """Open an ``encrypted_request`` (or an encrypted answer) of the session ``session_id``.
    A ``session_id`` other than the session's own fails, so ciphertext of another session
    cannot be lifted onto this one."""
    nonce = bytes.fromhex(enc.get("nonce", ""))
    if len(nonce) != 12:
        raise ValueError("nonce must be 12 bytes")
    if enc.get("session_id", session_id) != session_id:
        raise ValueError("session_id mismatch")
    plaintext = decrypt_session(key, nonce, bytes.fromhex(enc.get("encrypted_data", "")),
                                bytes.fromhex(enc.get("tag", "")), session_id)
    return json.loads(plaintext)


def encrypt_request(key: bytes, session_id: str, payload: dict, now: Optional[float] = None) -> dict:
    """Encrypt a forwarded-request payload into the wire ``encrypted_request``
    shape ``{encrypted_data, nonce, tag, session_id, encrypted_at}`` (all hex)."""
    nonce = secrets.token_bytes(12)
    ct_hex, tag_hex = encrypt_session(key, nonce, json.dumps(payload).encode(), session_id)
    return {
        "encrypted_data": ct_hex,
        "nonce": nonce.hex(),
        "tag": tag_hex,
        "session_id": session_id,
        "encrypted_at": time.time() if now is None else now,
    }


# ───────────────────────── RS256 client-token verification ──────────────────
def verify_rs256_token(public_key_pem, token: str, issuer: str = FEDERATION_ISSUER,
                       audience: str = FEDERATION_AUDIENCE) -> dict:
    """Verify an RS256 federation client token against the issuer's PEM public
    key, enforcing issuer/audience + exp/iat. Algorithm-pinned (no HS256
    downgrade). Returns the decoded claims; raises on failure."""
    import jwt

    return jwt.decode(
        token,
        public_key_pem.decode() if isinstance(public_key_pem, bytes) else public_key_pem,
        algorithms=["RS256"],
        audience=audience,
        issuer=issuer,
        options={"require": ["exp", "iat", "aud", "iss"]},
    )


MAX_PROOF_LIFETIME = 900.0      # seconds from now a proof may still be valid (senders use 300)


def task_hashes(task) -> set:
    """The hashes a proof may carry for `task`: SHA-256 over its JSON with sorted keys, in the
    spaced form Python writes and the compact form other implementations write."""
    return {hashlib.sha256(json.dumps(task, sort_keys=True).encode()).hexdigest(),
            hashlib.sha256(json.dumps(task, sort_keys=True,
                                      separators=(",", ":")).encode()).hexdigest()}


# ───────────────────────── delegation chains (SMCP A2A spec §6) ────────────
# A forwarded request carries one signed link per hop; each link can only narrow what the next
# agent may do (permissions, tools, hop budget, lifetime). Byte-compatible with SMCP's
# ``smcp_federated_auth.py`` (conformance vectors under ``delegation``).
DELEGATION_LINK_TYPE = "smcp-delegation"   # domain separation from forwarding proofs
DELEGATION_LINK_VERSION = 1
DEFAULT_DELEGATION_DEPTH = 3     # hop budget when the client token sets no max_delegation_depth
MAX_DELEGATION_DEPTH = 8         # hard ceiling, whatever the token asks for
DELEGATION_CLOCK_SKEW = 60.0     # seconds a link's issued_at may lie in the future
SCOPE_KEYS = frozenset({"permissions", "tools"})


def _canonical_json(obj) -> str:
    """Sorted keys, compact separators — the signing form used across SMCP."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def root_parent_hash(client_jwt: str) -> str:
    """The ``parent`` of a chain's first link: it binds the chain to one client token."""
    return hashlib.sha256(client_jwt.encode()).hexdigest()


def link_hash(signed_link: dict) -> str:
    """Hash of a signed link (``{link, signature, sig_alg}``): the next link's ``parent`` and a
    proof's ``chain_tip``. Covers the signature, so a link cannot be re-signed under another key
    and keep its place in the chain."""
    return hashlib.sha256(_canonical_json(signed_link).encode()).hexdigest()


def permission_covers(granted: str, requested: str) -> bool:
    """True when ``granted`` includes everything ``requested`` names. A trailing ``*`` is a
    prefix wildcard (``task:*`` covers ``task:storage``); a wildcard is never covered by a
    narrower grant (``task:storage`` does not cover ``task:*``)."""
    if granted == requested:
        return True
    if not granted.endswith("*"):
        return False
    prefix = granted[:-1]
    req = requested[:-1] if requested.endswith("*") else requested
    return req.startswith(prefix)


def _covered_by(requested: list, granted: list) -> list:
    return [r for r in requested if not any(permission_covers(g, r) for g in granted)]


def _validate_scope(scope: Any) -> dict:
    if not isinstance(scope, dict):
        raise ValueError("delegation scope must be an object")
    unknown = set(scope) - SCOPE_KEYS
    if unknown:
        # Fail closed: a dimension this node does not understand cannot be enforced.
        raise ValueError(f"unknown delegation scope keys: {sorted(unknown)}")
    if "permissions" not in scope:
        raise ValueError("delegation scope must list permissions")
    for key in SCOPE_KEYS & set(scope):
        value = scope[key]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError(f"delegation scope {key!r} must be a list of strings")
    return scope


def narrow_scope(parent: dict, requested: Optional[dict]) -> dict:
    """The scope a link may carry under ``parent``: ``requested`` if it is no wider, ``parent``
    itself when nothing is requested. Raises PermissionError on widening. ``tools`` absent means
    no restriction at that level; once a parent lists tools a child may only list a subset (and
    omitting the key inherits the parent's list)."""
    if requested is None:
        return {k: list(v) for k, v in parent.items()}
    _validate_scope(requested)
    wider = _covered_by(requested["permissions"], parent.get("permissions", []))
    if wider:
        raise PermissionError(f"delegation would widen permissions: {wider}")
    narrowed: dict = {"permissions": list(requested["permissions"])}
    parent_tools = parent.get("tools")
    if "tools" in requested:
        if parent_tools is not None:
            extra = _covered_by(requested["tools"], parent_tools)
            if extra:
                raise PermissionError(f"delegation would widen tools: {extra}")
        narrowed["tools"] = list(requested["tools"])
    elif parent_tools is not None:
        narrowed["tools"] = list(parent_tools)
    return narrowed


def node_allowed(patterns: list, node_id: str) -> bool:
    """``forwarding_allowed`` matching: exact ids or a trailing-``*`` prefix."""
    for pattern in patterns or []:
        if pattern.endswith("*"):
            if node_id.startswith(pattern[:-1]):
                return True
        elif pattern == node_id:
            return True
    return False


@dataclass
class DelegationContext:
    """The security context a node holds for a forwarded request: the client, the effective
    (narrowed) scope, the verified chain that produced it, and what is left of the hop budget and
    lifetime. Pass it to ``forward_request`` to delegate further — it can only get narrower."""
    client_jwt: str
    user: str
    scope: dict
    chain: list
    remaining_depth: int
    expires_at: float
    forwarding_allowed: list = field(default_factory=list)
    # The node the client token was handed to (``origin_node`` claim): only it may start a chain.
    origin: Optional[str] = None

    @property
    def holder(self) -> Optional[str]:
        """The node this context was delegated to (None for a root context)."""
        return self.chain[-1]["link"]["delegatee"] if self.chain else None

    @property
    def path(self) -> list:
        """The verified delegation path, client side first."""
        if not self.chain:
            return []
        return [l["link"]["delegator"] for l in self.chain] + [self.chain[-1]["link"]["delegatee"]]

    def allows(self, permission: str) -> bool:
        return any(permission_covers(g, permission) for g in self.scope.get("permissions", []))

    def allows_tool(self, tool: str) -> bool:
        tools = self.scope.get("tools")
        return tools is None or any(permission_covers(t, tool) for t in tools)

    def summary(self) -> dict:
        """What a tool handler needs to know (no token, no signatures)."""
        return {"user": self.user, "scope": {k: list(v) for k, v in self.scope.items()},
                "path": self.path, "remaining_depth": self.remaining_depth,
                "expires_at": self.expires_at}


def token_claims_unverified(client_jwt: str) -> dict:
    """The claims of a client token WITHOUT checking its signature — only for a sender building
    its own context (the receiver verifies) or a receiver with no issuer key configured."""
    try:
        import jwt
        claims = jwt.decode(client_jwt, options={"verify_signature": False})
        return claims if isinstance(claims, dict) else {}
    except Exception:  # noqa: BLE001 — not a JWT: no claims
        return {}


def _token_depth(claims: dict) -> int:
    depth = claims.get("max_delegation_depth", DEFAULT_DELEGATION_DEPTH)
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
        raise ValueError("client token max_delegation_depth must be a non-negative integer")
    return min(depth, MAX_DELEGATION_DEPTH)


def root_context(client_jwt: str, claims: dict) -> DelegationContext:
    """The full security context a client token grants, before any delegation."""
    if not isinstance(claims.get("permissions"), list) or "exp" not in claims:
        raise ValueError("client token must carry permissions and exp")
    scope: dict = {"permissions": list(claims["permissions"])}
    if "tools" in claims:
        scope["tools"] = list(claims["tools"])
    _validate_scope(scope)
    return DelegationContext(
        client_jwt=client_jwt, user=claims.get("user", "unknown"), scope=scope, chain=[],
        remaining_depth=_token_depth(claims), expires_at=float(claims["exp"]),
        forwarding_allowed=list(claims.get("forwarding_allowed", [])),
        origin=claims.get("origin_node") or None)


def extend_context(context: DelegationContext, signed_link: dict) -> DelegationContext:
    """The context ``signed_link`` hands to its delegatee."""
    link = signed_link["link"]
    return DelegationContext(
        client_jwt=context.client_jwt, user=context.user, scope=link["scope"],
        chain=context.chain + [signed_link], remaining_depth=link["depth"],
        expires_at=float(link["expires_at"]), forwarding_allowed=context.forwarding_allowed,
        origin=context.origin)


def _sign(canonical: str, hmac_secret: Optional[str], private_key_pem) -> tuple:
    """This node's proof key: PS256 with a private key, else the shared-secret HMAC."""
    if private_key_pem is not None:
        return sign_ps256_proof(private_key_pem, canonical), "PS256"
    if hmac_secret is None:
        raise ValueError("signing needs hmac_secret or private_key_pem")
    return hmac_sign_proof(hmac_secret, canonical), "HS256"


def delegate(context: DelegationContext, node_id: str, target_node: str, *,
             scope: Optional[dict] = None, ttl: Optional[float] = None,
             hmac_secret: Optional[str] = None, private_key_pem=None,
             now: Optional[float] = None) -> dict:
    """Sign one delegation link from ``node_id`` to ``target_node``. ``scope`` must be no wider
    than the context's (None keeps it); ``ttl`` can only shorten the lifetime. The link spends
    one hop of the budget. Raises PermissionError when this node does not hold the context or
    would widen it."""
    holder = context.holder
    if holder is not None and holder != node_id:
        raise PermissionError(f"node {node_id!r} does not hold this context (delegated to {holder!r})")
    if not node_allowed(context.forwarding_allowed, node_id):
        raise PermissionError(f"client token does not allow {node_id!r} to forward")
    if not context.chain and context.origin and context.origin != node_id:
        # Every hop holds the client token; without this, any allowed forwarder could restart
        # from its full scope and undo the narrowing upstream.
        raise PermissionError(
            f"only the token's origin node {context.origin!r} can start a delegation chain")
    if target_node == node_id or target_node in context.path:
        raise PermissionError(f"delegation to {target_node!r} would form a loop")
    if context.remaining_depth < 1:
        raise PermissionError("delegation budget exhausted (max_delegation_depth reached)")
    now = time.time() if now is None else now
    if context.expires_at <= now:
        raise PermissionError("delegation context has expired")
    expires_at = context.expires_at if ttl is None else min(context.expires_at, now + ttl)
    link = {
        "typ": DELEGATION_LINK_TYPE,
        "v": DELEGATION_LINK_VERSION,
        "parent": link_hash(context.chain[-1]) if context.chain else root_parent_hash(context.client_jwt),
        "delegator": node_id,
        "delegatee": target_node,
        "scope": narrow_scope(context.scope, scope),
        "depth": context.remaining_depth - 1,
        "issued_at": now,
        "expires_at": expires_at,
    }
    signature, sig_alg = _sign(_canonical_json(link), hmac_secret, private_key_pem)
    return {"link": link, "signature": signature, "sig_alg": sig_alg}


def verify_delegation_chain(validator: "ProofValidator", client_jwt: str, claims: dict,
                            chain: list, from_node: str,
                            now: Optional[float] = None) -> DelegationContext:
    """Verify a delegation chain presented to ``validator.node_id`` and return the narrowed
    context it grants. Raises ValueError on any break. Checked link by link: the signature (with
    the validator's algorithm pinning), the hash link to the parent (the first link's parent is
    the client token), that the delegator is the previous delegatee and is allowed to forward by
    the token, that scope only narrows, that the hop budget strictly decreases, that the lifetime
    only shortens and has not run out, and that no node appears twice. The last link must be
    from ``from_node`` (the authenticated sender) to this node."""
    now = time.time() if now is None else now
    context = root_context(client_jwt, claims)
    if not isinstance(chain, list) or not chain:
        raise ValueError("delegation chain must be a non-empty list")
    if len(chain) > MAX_DELEGATION_DEPTH:
        raise ValueError("delegation chain is longer than the protocol allows")
    first = chain[0].get("link") if isinstance(chain[0], dict) else None
    if context.origin and (not isinstance(first, dict) or first.get("delegator") != context.origin):
        raise ValueError(f"delegation chain must start at the token's origin node {context.origin!r}")

    seen: set = set()
    for i, signed in enumerate(chain):
        try:
            link = signed["link"]
            signature = signed["signature"]
            sig_alg = signed.get("sig_alg", "HS256")
        except (KeyError, TypeError, AttributeError):
            raise ValueError(f"delegation link {i} is malformed")
        if not isinstance(link, dict):
            raise ValueError(f"delegation link {i} is malformed")
        if link.get("typ") != DELEGATION_LINK_TYPE or link.get("v") != DELEGATION_LINK_VERSION:
            raise ValueError(f"delegation link {i} has an unknown type or version")
        delegator, delegatee = link.get("delegator"), link.get("delegatee")
        if not isinstance(delegator, str) or not isinstance(delegatee, str) or not delegator or not delegatee:
            raise ValueError(f"delegation link {i} must name delegator and delegatee")
        validator.check_signature(_canonical_json(link), signature, sig_alg, delegator,
                                  what=f"delegation link {i}")
        expected_parent = link_hash(chain[i - 1]) if i else root_parent_hash(client_jwt)
        if link.get("parent") != expected_parent:
            raise ValueError(f"delegation link {i} is not chained to its parent")
        if i and delegator != chain[i - 1]["link"]["delegatee"]:
            raise ValueError(f"delegation link {i} is not from the previous delegatee")
        if not node_allowed(context.forwarding_allowed, delegator):
            raise ValueError(f"client token does not allow {delegator!r} to forward")
        if i == 0:
            seen.add(delegator)
        if delegatee in seen:
            raise ValueError(f"delegation chain loops at link {i}")
        seen.add(delegatee)
        depth = link.get("depth")
        if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0 \
                or depth > context.remaining_depth - 1:
            raise ValueError(f"delegation link {i} does not spend the hop budget")
        if not isinstance(link.get("scope"), dict):
            raise ValueError(f"delegation link {i} must carry a scope")
        try:
            scope = narrow_scope(context.scope, link["scope"])
        except (PermissionError, ValueError) as e:
            raise ValueError(f"delegation link {i} scope: {e}")
        if scope != link["scope"]:
            # A link that omits `tools` under a parent that lists them inherits them; the signed
            # scope must say what it grants.
            raise ValueError(f"delegation link {i} scope must state inherited restrictions")
        expires_at, issued_at = link.get("expires_at"), link.get("issued_at")
        if isinstance(expires_at, bool) or isinstance(issued_at, bool) or \
                not isinstance(expires_at, (int, float)) or not isinstance(issued_at, (int, float)):
            raise ValueError(f"delegation link {i} must carry issued_at and expires_at")
        if expires_at > context.expires_at:
            raise ValueError(f"delegation link {i} outlives its parent")
        if expires_at <= now:
            raise ValueError(f"delegation link {i} has expired")
        if issued_at > now + DELEGATION_CLOCK_SKEW:
            raise ValueError(f"delegation link {i} is issued in the future")
        context = extend_context(context, signed)

    last = chain[-1]["link"]
    if last["delegatee"] != validator.node_id:
        raise ValueError(f"delegation chain ends at {last['delegatee']!r}, not this node")
    if last["delegator"] != from_node:
        raise ValueError(f"delegation chain's last delegator {last['delegator']!r} is not the sender {from_node!r}")
    return context


def authorize_task(context: DelegationContext, task: dict) -> None:
    """A forwarded task runs only inside its context: ``task:<type>`` must be a granted
    permission, and a task that names a ``tool`` must be inside the tool restriction."""
    required = f"task:{task.get('type', 'unknown')}"
    if not context.allows(required):
        raise PermissionError(f"delegated context lacks permission: {required}")
    tool = task.get("tool")
    if tool is not None and not context.allows_tool(str(tool)):
        raise PermissionError(f"delegated context does not allow tool: {tool}")


# ───────────────────────── stateful proof validator ────────────────────────
class ProofValidator:
    """Stateful forwarding-proof verifier — the counterpart to SMCP's
    ``verify_forwarding_proof``. Enforces algorithm pinning (a registered-key
    signer MUST be PS256; a strict node rejects HMAC), non-empty ``forwarded_to``
    bound to this node, ``from_node == forwarded_by``, expiry, and single-use
    nonces."""

    def __init__(self, node_id: str, hmac_secret: str, strict_asymmetric: bool = False,
                 seen_nonces: Optional[dict] = None) -> None:
        self.node_id = node_id
        self.hmac_secret = hmac_secret
        self.strict_asymmetric = strict_asymmetric
        self.peer_public_keys: dict[str, Any] = {}   # node_id -> PEM (str/bytes)
        # nonce -> when its proof expires. Pass one dict to every validator of a server, so a
        # proof used on one connection is used up on all of them.
        self._seen_nonces: dict[str, float] = seen_nonces if seen_nonces is not None else {}
        self._max_nonces = 100_000

    def register_peer_public_key(self, node_id: str, pem) -> None:
        self.peer_public_keys[node_id] = pem

    def check_signature(self, canonical: str, signature: str, sig_alg: str, signer: str,
                        what: str = "proof") -> None:
        """A signature by ``signer`` over ``canonical``, with algorithm pinning (a strict node
        accepts only PS256; a signer with a registered key must use PS256). Used for forwarding
        proofs and delegation links alike. Raises ValueError."""
        if self.strict_asymmetric and sig_alg != "PS256":
            raise ValueError(f"this node requires PS256 {what}s" if what == "proof"
                             else f"{what}: this node requires PS256")
        if signer in self.peer_public_keys and sig_alg != "PS256":
            raise ValueError(f"signer {signer!r} has a registered key; PS256 required")
        if sig_alg == "PS256":
            pem = self.peer_public_keys.get(signer)
            if pem is None:
                raise ValueError(f"no registered public key for signer {signer!r}")
            if not isinstance(signature, str) or not verify_ps256_proof(pem, canonical, signature):
                raise ValueError(f"invalid {what} signature")
        elif sig_alg == "HS256":
            if not isinstance(signature, str) or not hmac_verify_proof(self.hmac_secret, canonical, signature):
                raise ValueError(f"invalid {what} signature")
        else:
            raise ValueError(f"unsupported {what} signature algorithm {sig_alg!r}")

    def verify(self, signed: dict, from_node: str, now: Optional[float] = None) -> dict:
        """Verify a signed proof ``{proof, signature, sig_alg}``; return the proof
        dict on success. Consumes the nonce on success (single-use). Raises
        ValueError on any failure."""
        now = time.time() if now is None else now
        proof = signed["proof"]
        signature = signed["signature"]
        sig_alg = signed.get("sig_alg", "HS256")
        signer = proof.get("forwarded_by", "")
        canonical = canonical_proof(proof)

        # Algorithm pinning + signature.
        self.check_signature(canonical, signature, sig_alg, signer)

        # Target binding: non-empty and == self.
        target = proof.get("forwarded_to", "")
        if not target or target != self.node_id:
            raise ValueError(f"proof target {target!r} not this node")
        # Transport sender must match the signature-verified signer.
        if from_node != signer:
            raise ValueError(f"from_node {from_node!r} != forwarded_by {signer!r}")
        # Expiry — and not further off than a proof has reason to be: the signer picks it, and
        # the nonce has to be remembered until then.
        expires_at = float(proof.get("expires_at", 0))
        if expires_at < now:
            raise ValueError("proof expired")
        if expires_at - now > MAX_PROOF_LIFETIME:
            raise ValueError("proof expires too far in the future")
        # Replay: single-use nonce, remembered until its proof has expired (never forgotten
        # while the proof could still be used).
        nonce = proof.get("nonce", "")
        if not nonce or nonce in self._seen_nonces:
            raise ValueError("nonce replay or missing")
        if len(self._seen_nonces) >= self._max_nonces:
            for old in [n for n, until in self._seen_nonces.items() if until < now]:
                del self._seen_nonces[old]
            if len(self._seen_nonces) >= self._max_nonces:
                raise ValueError("too many proofs in flight")
        self._seen_nonces[nonce] = expires_at
        return proof


# ───────────────────────── results back to the sender (§9) ─────────────────
# A forwarded task may carry a reply ticket; the worker answers with numbered result messages
# signed by its proof key, which the sender fetches (federated_result_poll) or the worker pushes
# (federated_result). A result is data: it carries no client token, grants nothing and runs
# nothing, so delivering one is not a chain loop (§6).
REPLY_TYPE = "smcp-reply"
RESULT_TYPE = "smcp-result"
RESULT_VERSION = 1
MAX_REPLY_LIFETIME = 30 * 86400.0   # how far ahead a ticket's accept_until may lie
RESULT_CLOCK_SKEW = 60.0            # seconds a result's issued_at may lie in the future
MAX_RESULT_WAIT = 25.0              # seconds a poll may wait for a result
MAX_RESULTS_KEPT = 100              # unacknowledged results a worker keeps per ticket
MAX_RESULT_BYTES = 65536            # canonical size of one result message
RESULT_STATUSES = frozenset({"accepted", "running", "done", "failed", "rejected",
                             "cancelled", "expired"})
FINAL_STATUSES = frozenset({"done", "failed", "rejected", "cancelled", "expired"})
DELIVERY_MODES = frozenset({"pull", "push"})
RESULT_VERBS = ("federated_result_poll", "federated_result")


def reply_tip(reply: dict) -> str:
    """SHA-256 of a reply ticket's canonical JSON: what the forwarding proof carries."""
    return hashlib.sha256(_canonical_json(reply).encode()).hexdigest()


def new_reply(to_node: str, *, accept_until: Optional[float] = None, modes=("pull",),
              ticket: Optional[str] = None, now: Optional[float] = None) -> dict:
    """A reply ticket for a request this node forwards (§9.1)."""
    now = time.time() if now is None else now
    accept_until = float(accept_until if accept_until is not None else now + 86400.0)
    if accept_until <= now or accept_until - now > MAX_REPLY_LIFETIME:
        raise ValueError("accept_until must be in the future and at most 30 days ahead")
    modes = sorted(set(modes) | {"pull"})
    if set(modes) - DELIVERY_MODES:
        raise ValueError(f"modes are {sorted(DELIVERY_MODES)}")
    return {"typ": REPLY_TYPE, "v": RESULT_VERSION, "ticket": ticket or secrets.token_hex(32),
            "to": to_node, "accept_until": accept_until, "modes": modes}


def check_reply(reply: Any, from_node: str, now: Optional[float] = None) -> dict:
    """What a worker checks of a reply ticket that came with a forwarded request (the proof's
    reply_tip has been checked already). Raises ValueError."""
    now = time.time() if now is None else now
    if not isinstance(reply, dict) or reply.get("typ") != REPLY_TYPE or reply.get("v") != RESULT_VERSION:
        raise ValueError("reply has an unknown type or version")
    if set(reply) - {"typ", "v", "ticket", "to", "accept_until", "modes"}:
        raise ValueError("reply has unknown fields")
    ticket = reply.get("ticket")
    if not isinstance(ticket, str) or len(ticket) != 64 or any(c not in "0123456789abcdef" for c in ticket):
        raise ValueError("reply ticket must be 32 bytes of lowercase hex")
    if reply.get("to") != from_node:
        raise ValueError("reply is addressed to another node than the sender")
    until = reply.get("accept_until")
    if isinstance(until, bool) or not isinstance(until, (int, float)) or until <= now \
            or until - now > MAX_REPLY_LIFETIME + RESULT_CLOCK_SKEW:
        raise ValueError("reply accept_until is past or too far ahead")
    modes = reply.get("modes")
    if not isinstance(modes, list) or "pull" not in modes or set(modes) - DELIVERY_MODES:
        raise ValueError("reply modes must include pull, and only pull and push")
    return reply


def result_message(ticket: str, task_hash: str, from_node: str, to_node: str, seq: int,
                   status: str, *, result: Any = None, note: Optional[str] = None,
                   final: Optional[bool] = None, issued_at: Optional[float] = None) -> dict:
    """An unsigned result message (§9.2)."""
    if status not in RESULT_STATUSES:
        raise ValueError(f"status is one of {sorted(RESULT_STATUSES)}")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        raise ValueError("seq starts at 1")
    msg = {"typ": RESULT_TYPE, "v": RESULT_VERSION, "ticket": ticket, "task_hash": task_hash,
           "from": from_node, "to": to_node, "seq": seq, "status": status,
           "final": bool(status in FINAL_STATUSES if final is None else final),
           "result": result, "note": note,
           "issued_at": float(time.time() if issued_at is None else issued_at)}
    if len(_canonical_json(msg).encode()) > MAX_RESULT_BYTES:
        raise ValueError(f"a result message is at most {MAX_RESULT_BYTES} bytes")
    return msg


def sign_result(msg: dict, *, hmac_secret: Optional[str] = None, private_key_pem=None) -> dict:
    """``{result, signature, sig_alg}``, signed with the key this node signs its proofs with."""
    signature, sig_alg = _sign(_canonical_json(msg), hmac_secret, private_key_pem)
    return {"result": msg, "signature": signature, "sig_alg": sig_alg}


class ResultInbox:
    """Sender side of §9: the tickets this node issued, and the results it accepted. Signatures
    are checked by ``validator`` (§5's pinning: a node with a registered key must sign PS256).
    Thread-safe; one inbox serves the client that forwards and the server that takes pushes."""

    def __init__(self, node_id: str, validator: "ProofValidator", max_tickets: int = 10_000) -> None:
        self.node_id = node_id
        self.validator = validator
        self.max_tickets = max_tickets
        self.tickets: dict[str, dict] = {}
        self._lock = threading.Lock()

    def issue(self, worker: str, task_hash: str, reply: dict, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            for t in [t for t, r in self.tickets.items() if r["accept_until"] < now]:
                del self.tickets[t]
            if len(self.tickets) >= self.max_tickets:
                raise ValueError("too many open reply tickets")
            self.tickets[reply["ticket"]] = {"worker": worker, "task_hash": task_hash,
                                             "accept_until": float(reply["accept_until"]),
                                             "last": 0, "final": False, "results": []}

    def after(self, ticket: str) -> int:
        record = self.tickets.get(ticket)
        return record["last"] if record else 0

    def done(self, ticket: str) -> bool:
        record = self.tickets.get(ticket)
        return bool(record and record["final"])

    def accept(self, signed_results: list, from_node: Optional[str] = None,
               now: Optional[float] = None) -> list:
        """Check results (§9.3) and keep the new ones; returns the messages accepted. A duplicate
        is dropped; anything else wrong raises ValueError, and what came before it in the batch
        stays accepted."""
        now = time.time() if now is None else now
        accepted: list = []
        with self._lock:
            for signed in signed_results:
                msg = self._check(signed, from_node, now)
                if msg is None:
                    continue
                record = self.tickets[msg["ticket"]]
                record["last"], record["final"] = msg["seq"], bool(msg["final"])
                record["results"].append(msg)
                accepted.append(msg)
        return accepted

    def _check(self, signed: Any, from_node: Optional[str], now: float) -> Optional[dict]:
        if not isinstance(signed, dict) or not isinstance(signed.get("result"), dict):
            raise ValueError("a result is {result, signature, sig_alg}")
        msg = signed["result"]
        if msg.get("typ") != RESULT_TYPE or msg.get("v") != RESULT_VERSION:
            raise ValueError("result has an unknown type or version")
        record = self.tickets.get(msg.get("ticket"))
        if record is None:
            raise ValueError("result for a ticket this node did not issue (or has forgotten)")
        if msg.get("to") != self.node_id:
            raise ValueError("result is addressed to another node")
        if msg.get("from") != record["worker"] or (from_node is not None and from_node != record["worker"]):
            raise ValueError("result is not from the node the task was forwarded to")
        if msg.get("task_hash") != record["task_hash"]:
            raise ValueError("result is for another task")
        issued = msg.get("issued_at")
        if isinstance(issued, bool) or not isinstance(issued, (int, float)) or issued > record["accept_until"]:
            raise ValueError("result issued after the ticket's accept_until")
        if issued > now + RESULT_CLOCK_SKEW:
            raise ValueError("result is issued in the future")
        self.validator.check_signature(_canonical_json(msg), signed.get("signature"),
                                       signed.get("sig_alg", "HS256"), msg["from"], what="result")
        seq = msg.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            raise ValueError("result seq must be a positive integer")
        if seq <= record["last"]:
            return None                                   # a duplicate
        if record["final"]:
            raise ValueError("result after the final one")
        if seq != record["last"] + 1:
            raise ValueError(f"result {seq} where {record['last'] + 1} belongs (ask again from there)")
        return msg


class ResultOutbox:
    """Worker side of §9: the tickets of forwarded requests, and the results made for them. One
    outbox per server (a sender may poll on another connection than it forwarded on).
    Thread-safe: a task running elsewhere may ``post`` while a poll waits."""

    def __init__(self, node_id: str, *, hmac_secret: Optional[str] = None, private_key_pem=None,
                 keep: int = MAX_RESULTS_KEPT, max_tickets: int = 10_000) -> None:
        self.node_id = node_id
        self._hmac_secret = hmac_secret
        self._private_key_pem = private_key_pem
        self.keep = keep
        self.max_tickets = max_tickets
        self.tickets: dict[str, dict] = {}
        self._cond = threading.Condition()

    def register(self, reply: dict, task_hash: str, from_node: str, now: Optional[float] = None) -> str:
        check_reply(reply, from_node, now)
        with self._cond:
            self._expire()
            if reply["ticket"] in self.tickets:
                raise ValueError("reply ticket already in use")
            if len(self.tickets) >= self.max_tickets:
                raise ValueError("too many open reply tickets")
            self.tickets[reply["ticket"]] = {"to": from_node, "task_hash": task_hash,
                                             "accept_until": float(reply["accept_until"]),
                                             "modes": list(reply["modes"]), "seq": 0,
                                             "acked": 0, "final": False, "out": []}
        return reply["ticket"]

    def _expire(self) -> None:
        now = time.time()
        for t in [t for t, r in self.tickets.items()
                  if r["accept_until"] < now or (r["final"] and r["acked"] >= r["seq"])]:
            del self.tickets[t]

    def post(self, ticket: str, status: str, *, result: Any = None,
             note: Optional[str] = None) -> Optional[dict]:
        """Make and sign the next result for ``ticket`` (None once it is final or forgotten)."""
        with self._cond:
            record = self.tickets.get(ticket)
            if record is None or record["final"]:
                return None
            msg = result_message(ticket, record["task_hash"], self.node_id, record["to"],
                                 record["seq"] + 1, status, result=result, note=note)
            signed = sign_result(msg, hmac_secret=self._hmac_secret,
                                 private_key_pem=self._private_key_pem)
            record["seq"], record["final"] = msg["seq"], msg["final"]
            record["out"].append(signed)
            if len(record["out"]) > self.keep:
                # drop the oldest non-final ones; the final one is never dropped
                record["out"] = record["out"][-self.keep:]
            self._cond.notify_all()
            return signed

    def poll(self, ticket: str, after: int, poller: str, wait: float = 0.0) -> dict:
        """The results after ``after`` (acknowledging 1..after), waiting up to ``wait`` seconds
        (at most 25) for one. Only the node the ticket is addressed to may poll it. Blocks: from
        an event loop, call it in an executor (:meth:`FederationReceiver.result_poll_async`)."""
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ValueError("after is a non-negative integer")
        wait = max(0.0, min(float(wait or 0), MAX_RESULT_WAIT))
        deadline = time.time() + wait
        with self._cond:
            record = self.tickets.get(ticket)
            if record is None or record["to"] != poller:
                raise ValueError("no such reply ticket for this node")
            record["acked"] = max(record["acked"], min(after, record["seq"]))
            record["out"] = [s for s in record["out"] if s["result"]["seq"] > record["acked"]]
            while not record["out"] and not record["final"]:
                left = deadline - time.time()
                if left <= 0:
                    break
                self._cond.wait(left)
            results = [s for s in record["out"] if s["result"]["seq"] > after]
            self._expire()
            return {"results": results, "more": False}

    def pending(self, ticket: str) -> list:
        """Unacknowledged results of ``ticket``, for a push."""
        with self._cond:
            record = self.tickets.get(ticket)
            return list(record["out"]) if record else []

    def acknowledge(self, ticket: str, upto: int) -> None:
        with self._cond:
            record = self.tickets.get(ticket)
            if record is None:
                return
            record["acked"] = max(record["acked"], min(int(upto), record["seq"]))
            record["out"] = [s for s in record["out"] if s["result"]["seq"] > record["acked"]]
            self._expire()


# ───────────────────────── receiver (server side) ──────────────────────────
class FederationReceiver:
    """Receiver-side federation state for one SMCP connection: holds the ECDH
    session keys established via ``federated_key_exchange`` and the proof
    validator. Mirrors malgra's per-connection ``FedRuntime``/``ConnState``.

    ``key_exchange`` and ``forward`` take the ``parameters`` dict of a
    ``tool_invoke`` for the respective verb and return the tool ``result``.
    """

    def __init__(self, node_id: str, hmac_secret: str, *, issuer_pem=None,
                 strict_asymmetric: bool = False,
                 dispatch: Optional[Callable[[dict, Optional[str], dict], Any]] = None,
                 seen_nonces: Optional[dict] = None,
                 require_delegation_chain: bool = False,
                 outbox: Optional[ResultOutbox] = None,
                 inbox: Optional[ResultInbox] = None) -> None:
        self.node_id = node_id
        # §9: the server's outbox (results of tasks forwarded to this node, polled by their
        # senders) and inbox (results pushed back for tasks this node forwarded). Without an
        # outbox a reply ticket is ignored, as by a node that does not implement §9.
        self.outbox = outbox
        self.inbox = inbox
        self.issuer_pem = issuer_pem
        # Refuse forwarded requests without a delegation chain (spec §6). Off by default, so an
        # older peer that forwards without one still interoperates under the token's own scope.
        self.require_delegation_chain = require_delegation_chain
        self.validator = ProofValidator(node_id, hmac_secret, strict_asymmetric,
                                        seen_nonces=seen_nonces)
        self.sessions: dict[str, bytes] = {}   # from_node -> session key
        # Optional hook to run the forwarded task against this node's real tools.
        # dispatch(task, client_user, forwarding_metadata) -> result (sync). When
        # None, a malgra-style acknowledgement is returned (matches malgra's
        # server, which verifies and acks without running the inner task).
        self._dispatch = dispatch

    def register_peer_public_key(self, node_id: str, pem) -> None:
        self.validator.register_peer_public_key(node_id, pem)

    def key_exchange(self, params: dict) -> dict:
        peer_node = params.get("peer_node")
        peer_pub_hex = params.get("peer_pub_hex")
        if not peer_node or not peer_pub_hex:
            raise ValueError("federated_key_exchange requires peer_node and peer_pub_hex")
        my_pub_hex, key = perform_ecdh_exchange(peer_pub_hex, self.node_id, peer_node)
        self.sessions[peer_node] = key
        return {"peer_pub_hex": my_pub_hex}

    def _open(self, params: dict, verb: str) -> tuple:
        """``(from_node, request)``: the encrypted request of a federation verb, opened with the
        ECDH session of its sender."""
        from_node = params.get("from_node")
        enc = params.get("encrypted_request")
        if not from_node or not isinstance(enc, dict):
            raise ValueError(f"{verb} requires from_node and encrypted_request")
        key = self.sessions.get(from_node)
        if key is None:
            raise ValueError("no ECDH session for sender (federated_key_exchange required first)")
        request = decrypt_request(key, session_id_for(self.node_id, from_node), enc)
        if not isinstance(request, dict):
            raise ValueError(f"{verb}: the request is not an object")
        return from_node, request

    def _seal(self, from_node: str, payload: dict) -> dict:
        return encrypt_request(self.sessions[from_node], session_id_for(self.node_id, from_node), payload)

    def forward(self, params: dict, now: Optional[float] = None) -> dict:
        from_node, request = self._open(params, "federated_forward")

        # Forwarding proof: signature/pinning, target + from_node binding, expiry,
        # single-use nonce (the validator's cache persists for this connection).
        proof = self.validator.verify(request["auth_proof"], from_node, now=now)
        # The proof is for one task: the one whose hash it carries. Without this check, a proof
        # signed for a harmless task would carry any other.
        if not isinstance(request.get("task"), dict) or \
                proof.get("task_hash") not in task_hashes(request["task"]):
            raise ValueError("proof is not for this task (task_hash mismatch)")

        # Forwarded client token (RS256), when an issuer key is configured.
        client_jwt = proof.get("client_jwt", "")
        client_user = None
        claims = None
        if self.issuer_pem:
            claims = verify_rs256_token(self.issuer_pem, client_jwt)
            client_user = claims.get("user")

        # The security context (spec §6): the narrowed scope the delegation chain grants, never
        # the raw client token. The proof commits to the chain tip, so a chain cannot be swapped
        # under a valid proof.
        context = self._context(request, proof, client_jwt, claims, from_node, now)

        task = request["task"]
        if context is not None:
            authorize_task(context, task)

        # §9: a reply ticket, bound to the proof like the chain
        ticket = None
        if self.outbox is not None:
            reply = request.get("reply")
            tip = proof.get("reply_tip", "")
            if reply is not None:
                if not tip or reply_tip(reply) != tip:
                    raise ValueError("reply ticket does not match the proof's reply_tip")
                ticket = self.outbox.register(reply, proof["task_hash"], from_node, now)
            elif tip:
                raise ValueError("proof names a reply_tip but no reply ticket was sent")

        metadata = request.get("forwarding_metadata", {})
        metadata = dict(metadata) if isinstance(metadata, dict) else {}
        if context is not None:
            metadata["delegation"] = context.summary()
            # To delegate a sub-task further: forward_request(..., context=metadata["delegation_context"])
            metadata["delegation_context"] = context
        if ticket:
            # A dispatch that goes on working after it returns sets metadata["reply_pending"] and
            # reports with the server's post_result(ticket, ...) as the task goes on; otherwise
            # what it returns is the result.
            metadata["reply_ticket"] = ticket
        if self._dispatch is not None:
            try:
                out = self._dispatch(task, client_user, metadata)
            except Exception as e:
                if ticket:
                    self.outbox.post(ticket, "failed", note=str(e))
                raise
        else:
            now2 = time.time() if now is None else now
            out = {
                "status": "success",
                "processed_by": self.node_id,
                "processed_at": float(now2),
                "task_type": task.get("type"),
                "client": client_user,
            }
            if context is not None:
                out["scope"] = context.scope
                out["forwarding_chain"] = context.path if context.chain else [from_node, self.node_id]
        if not ticket:
            return out
        if not metadata.get("reply_pending"):
            self.outbox.post(ticket, "done", result=out)
        out = dict(out) if isinstance(out, dict) else {"result": out}
        out["reply"] = {"ticket": ticket, "accepted": True}
        return out

    def result_poll(self, params: dict) -> dict:
        """``federated_result_poll`` (§9.4) without waiting: the results after ``after``."""
        from_node, req, ticket, after, _ = self._poll_request(params)
        return self._seal(from_node, self.outbox.poll(ticket, after, from_node, 0.0))

    async def result_poll_async(self, params: dict) -> dict:
        """``federated_result_poll`` (§9.4): waits up to ``wait`` seconds (at most 25) for a
        result, off the event loop."""
        import asyncio
        from_node, req, ticket, after, wait = self._poll_request(params)
        out = await asyncio.get_running_loop().run_in_executor(
            None, self.outbox.poll, ticket, after, from_node, wait)
        return self._seal(from_node, out)

    def _poll_request(self, params: dict) -> tuple:
        if self.outbox is None:
            raise ValueError("this node does not report results (§9)")
        from_node, req = self._open(params, "federated_result_poll")
        after = req.get("after", 0) or 0
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ValueError("after is a non-negative integer")
        wait = req.get("wait", 0) or 0
        if isinstance(wait, bool) or not isinstance(wait, (int, float)):
            raise ValueError("wait is a number of seconds")
        return from_node, req, str(req.get("ticket", "")), after, float(wait)

    def result_push(self, params: dict) -> dict:
        """``federated_result`` (§9.4): results pushed back for a task this node forwarded.
        Answers the highest seq accepted (which acknowledges up to it)."""
        if self.inbox is None:
            raise ValueError("this node takes no pushed results (§9)")
        from_node, req = self._open(params, "federated_result")
        results = req.get("results")
        if not isinstance(results, list):
            raise ValueError("federated_result requires a list of results")
        self.inbox.accept(results, from_node)
        last = None
        for r in results:
            ticket = r.get("result", {}).get("ticket") if isinstance(r, dict) else None
            if ticket in self.inbox.tickets:
                last = self.inbox.after(ticket) or None
        return self._seal(from_node, {"accepted": last})

    def _context(self, request: dict, proof: dict, client_jwt: str, claims: Optional[dict],
                 from_node: str, now: Optional[float]) -> Optional[DelegationContext]:
        """The context a forwarded request runs in, or None when nothing can be checked (an older
        peer without a chain, and no issuer key to read the token's own scope with)."""
        chain = request.get("delegation_chain")
        tip = proof.get("chain_tip", "")
        if chain is not None:
            if not tip:
                raise ValueError("delegation chain sent without a chain_tip in the proof")
            if not isinstance(chain, list) or not chain or not isinstance(chain[-1], dict) \
                    or link_hash(chain[-1]) != tip:
                raise ValueError("delegation chain does not match the proof's chain_tip")
            # Without an issuer key the token's own claims are not verified, but every link still
            # is: the forwarders' narrowing holds, measured from the scope the token states.
            return verify_delegation_chain(
                self.validator, client_jwt,
                claims if claims is not None else token_claims_unverified(client_jwt),
                chain, from_node, now=now)
        if tip:
            raise ValueError("proof names a chain_tip but no delegation chain was sent")
        if self.require_delegation_chain:
            raise ValueError("this node requires a delegation chain")
        if claims is None:
            return None
        # Single hop from an older peer: the token's own scope — but only from the node the token
        # was handed to, when it names one.
        context = root_context(client_jwt, claims)
        if context.origin and context.origin != from_node:
            raise ValueError("a request without a delegation chain must come from the token's "
                             f"origin node {context.origin!r}")
        return context


# ───────────────────────── sender (client side) ────────────────────────────
def build_signed_proof(client_jwt: str, task: dict, target_node: str, forwarder_node: str, *,
                       hmac_secret: Optional[str] = None, private_key_pem=None,
                       now: Optional[float] = None, chain_tip: str = "",
                       reply_tip: str = "") -> dict:
    """Build + sign a forwarding proof bound to ``target_node`` (and to the tip of the delegation
    chain sent with it, when there is one). Uses PS256 when a private key is given (unforgeable
    per-node), else the shared-secret HMAC."""
    now = time.time() if now is None else now
    task_hash = hashlib.sha256(json.dumps(task, sort_keys=True).encode()).hexdigest()
    proof = {
        "client_jwt": client_jwt,
        "forwarded_by": forwarder_node,
        "forwarded_at": now,
        "task_hash": task_hash,
        "forwarded_to": target_node,
        "nonce": str(uuid.uuid4()),
        "expires_at": now + 300,
    }
    if chain_tip:
        # Only when a chain travels with the request, so chain-less proofs keep their form.
        proof["chain_tip"] = chain_tip
    if reply_tip:
        # Likewise only when a reply ticket travels with the request (§9).
        proof["reply_tip"] = reply_tip
    canonical = canonical_proof(proof)
    if private_key_pem is not None:
        return {"proof": proof, "signature": sign_ps256_proof(private_key_pem, canonical), "sig_alg": "PS256"}
    if hmac_secret is None:
        raise ValueError("build_signed_proof needs hmac_secret or private_key_pem")
    return {"proof": proof, "signature": hmac_sign_proof(hmac_secret, canonical), "sig_alg": "HS256"}


async def forward_request(invoke: Callable[..., Awaitable[Any]], node_id: str, target_node: str,
                          task: dict, client_jwt: Optional[str] = None, *,
                          hmac_secret: Optional[str] = None, private_key_pem=None,
                          context: Optional[DelegationContext] = None,
                          scope: Optional[dict] = None, ttl: Optional[float] = None,
                          inbox: Optional[ResultInbox] = None,
                          reply_until: Optional[float] = None,
                          reply_modes=("pull",)) -> Any:
    """Sender side of A2A federation over an ``invoke(tool_name, **params)``
    transport (e.g. :meth:`SMCPClient.invoke_tool`). Runs the ECDH key exchange,
    signs a delegation link and a forwarding proof, GCM-encrypts the request, and
    calls ``federated_forward`` on the downstream node. Returns the node's result.

    Start from the client token at the node it was handed to, or pass the ``context`` a
    forwarded request arrived with (``metadata["delegation_context"]``) to delegate further.
    ``scope`` narrows what ``target_node`` may do (None keeps the current scope); ``ttl``
    shortens how long it may. A token without federation claims (permissions, exp) is forwarded
    without a chain, as older nodes did.

    With an ``inbox`` the request carries a reply ticket (§9): the target reports the task as
    signed results, fetched with :func:`poll_results` (or pushed to this node's server, with
    "push" in ``reply_modes``). The answer names the ticket under ``reply``; a target that does
    not implement §9 answers without it."""
    if context is None:
        if client_jwt is None:
            raise ValueError("forward_request needs a client_jwt or a delegation context")
        try:
            context = root_context(client_jwt, token_claims_unverified(client_jwt))
        except ValueError:
            context = None
    chain: list = []
    if context is not None:
        client_jwt = context.client_jwt
        link = delegate(context, node_id, target_node, scope=scope, ttl=ttl,
                        hmac_secret=hmac_secret, private_key_pem=private_key_pem)
        chain = context.chain + [link]
    elif scope is not None:
        raise ValueError("narrowing a scope needs a client token with federation claims")

    ephemeral, my_pub_hex = initiator_ecdh_start()
    ke = await invoke("federated_key_exchange", peer_node=node_id, peer_pub_hex=my_pub_hex)
    peer_pub_hex = ke["peer_pub_hex"]
    key = initiator_ecdh_finish(ephemeral, peer_pub_hex, node_id, target_node)

    reply = new_reply(node_id, accept_until=reply_until, modes=reply_modes) if inbox is not None else None
    signed = build_signed_proof(client_jwt, task, target_node, node_id,
                                hmac_secret=hmac_secret, private_key_pem=private_key_pem,
                                chain_tip=link_hash(chain[-1]) if chain else "",
                                reply_tip=reply_tip(reply) if reply else "")
    if reply:
        inbox.issue(target_node, signed["proof"]["task_hash"], reply)
    payload = {
        "task": task,
        "auth_proof": signed,
        "forwarding_metadata": {
            "original_client": context.user if context is not None else None,
            "forwarding_path": [l["link"]["delegator"] for l in chain] if chain else [node_id],
            "task_id": task.get("task_id", str(uuid.uuid4())),
            "timestamp": time.time(),
        },
    }
    if chain:
        payload["delegation_chain"] = chain
    if reply:
        payload["reply"] = reply
    enc = encrypt_request(key, session_id_for(node_id, target_node), payload)
    return await invoke("federated_forward", from_node=node_id, encrypted_request=enc)


async def _session(invoke: Callable[..., Awaitable[Any]], node_id: str, peer: str) -> tuple:
    """A fresh forward-secret session with ``peer`` over ``invoke``: ``(key, session_id)``."""
    ephemeral, my_pub_hex = initiator_ecdh_start()
    ke = await invoke("federated_key_exchange", peer_node=node_id, peer_pub_hex=my_pub_hex)
    return (initiator_ecdh_finish(ephemeral, ke["peer_pub_hex"], node_id, peer),
            session_id_for(node_id, peer))


async def poll_results(invoke: Callable[..., Awaitable[Any]], node_id: str, target_node: str,
                       ticket: str, inbox: ResultInbox, *, wait: float = 0.0) -> list:
    """Fetch and check the results of a task forwarded with a reply ticket (§9.4), over an
    ``invoke`` connected to ``target_node``. Returns the new ones; all of the ticket's results so
    far are in ``inbox.tickets[ticket]["results"]``. Polling from the last accepted ``seq``
    acknowledges what came before, so the worker may forget it."""
    key, sid = await _session(invoke, node_id, target_node)
    enc = encrypt_request(key, sid, {"ticket": ticket, "after": inbox.after(ticket),
                                     "wait": max(0.0, min(float(wait), MAX_RESULT_WAIT))})
    answer = await invoke("federated_result_poll", from_node=node_id, encrypted_request=enc)
    out = decrypt_request(key, sid, answer)
    return inbox.accept(list(out.get("results") or []) if isinstance(out, dict) else [], target_node)


async def push_results(invoke: Callable[..., Awaitable[Any]], node_id: str, outbox: ResultOutbox,
                       ticket: str) -> Optional[int]:
    """Push a ticket's unacknowledged results to the node that sent the task (§9.4), over an
    ``invoke`` connected to that node, when its ticket accepts push. Returns the highest seq it
    accepted (None when nothing was pushed or nothing accepted)."""
    record = outbox.tickets.get(ticket)
    if record is None or "push" not in record["modes"]:
        return None
    pending = outbox.pending(ticket)
    if not pending:
        return None
    key, sid = await _session(invoke, node_id, record["to"])
    enc = encrypt_request(key, sid, {"results": pending})
    answer = await invoke("federated_result", from_node=node_id, encrypted_request=enc)
    accepted = decrypt_request(key, sid, answer)
    accepted = accepted.get("accepted") if isinstance(accepted, dict) else None
    if isinstance(accepted, int) and not isinstance(accepted, bool):
        outbox.acknowledge(ticket, accepted)
        return accepted
    return None
