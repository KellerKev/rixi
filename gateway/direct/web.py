"""HTTP API for direct mode, on websaw-ng.

    GET    /api/templates                 what can be claimed, with prices
    POST   /api/boxes                     claim a box   {template, zone?, ttl?, idle_timeout?, ssh_key?,
                                                         unprivileged?}
    GET    /api/boxes                     your tenant's boxes (admin: all, or ?tenant=)
    GET    /api/boxes/<id>
    DELETE /api/boxes/<id>                release it now
    POST   /api/boxes/<id>/revoke         {jti} — the box refuses that token from its next heartbeat
    GET    /api/usage?since=              billable box time and volume GB-hours (admin: all, or ?tenant=)
    POST   /api/boxes/<id>/stop · /start   power a ready box off (disk kept) · back on
    POST   /api/volumes · GET · DELETE /api/volumes/<id>   persistent volumes
    POST   /api/buckets · GET · GET|PATCH|DELETE /api/buckets/<id>   S3 buckets (?force=1 empties)
           PATCH {expire_days?, public?, public_cap_gb?, cors_origins?, public_blocked? (admin)}
    GET    /api/buckets/<id>/objects?prefix=&token=   one folder of a bucket (the console)
    POST   /api/buckets/<id>/presign      {op, key, upload_id?, part?, inline?} — a URL for the browser
    POST   /api/buckets/<id>/delete-objects   {keys?, prefixes?}
    POST   /api/buckets/<id>/shares       {key, hours, filename?, max_downloads?} — a share link
    GET    /api/shares?bucket=&token= · DELETE /api/shares/<id>   share links · revoke one
    GET    /api/storage                   endpoint, regions and cost prices of the storage
    GET    /s/<token>                     public: opens a share link (a short-lived download)
    GET    /api/storage/boxes             boxes that wrote objects with their own key
    GET    /api/boxes/<id>/objects?before=   what that box wrote, newest first
    POST   /api/s3-keys · GET · DELETE /api/s3-keys/<access key>     S3 keys (secret shown once;
           {ttl, subject} makes a short-lived data key, not listed, not counted in the limit)
    POST   /api/tenants/<tenant>/stop     admin: release every box of a tenant
    POST   /gw/heartbeat                  box → gateway; authenticated by the box's own secret
    GET    /healthz

Callers present a JWT; the tenant comes from a configurable claim and every read and write is
scoped to it. Another tenant's box answers 404, never 403, so ids cannot be probed.

Each `build_app()` returns an isolated websaw-ng app (its own router), so tests and embedders can
mount several side by side. Service calls may block (provider APIs, the authorizer), so handlers
run them in a worker thread.
"""
from __future__ import annotations

import asyncio
import html
import json
import math
from typing import Optional

import ombott_ng
from websaw_ng import DefaultApp
from websaw_ng.core import BaseContext
from websaw_ng.core.fixture import Fixture
from websaw_ng.renders import jsonfy

from ..auth import JwtVerifier
from .service import Caller, Denied, DirectService, NotFound


def json_error(status: int, detail: str) -> ombott_ng.HTTPResponse:
    return ombott_ng.HTTPResponse(body=json.dumps({"detail": detail}), status=status,
                                  headers={"Content-Type": "application/json"})


def _error_body(err: ombott_ng.HTTPError) -> str:
    """Every error ombott raises itself (unknown path, wrong method) answered as
    `{"detail": ...}` JSON, like `json_error`. Replaces ombott's
    default handler, which renders an HTML template its package does not ship (every such
    error became "Critical error" with status 500) and, on a JSON request, puts the
    exception and traceback in the body."""
    code = err.status_code
    ombott_ng.response.headers["Content-Type"] = "application/json"
    if code >= 500:
        detail = "internal server error"
    elif code == 404:
        detail = "not found"
    elif code == 405:
        detail = "method not allowed"
    else:
        detail = err.body if isinstance(err.body, str) and err.body else "request refused"
    return json.dumps({"detail": detail})


def _page(status: int, message: str) -> ombott_ng.HTTPResponse:
    """A plain page for people who open a share link that no longer works."""
    body = ("<!doctype html><meta charset=utf-8><meta name=viewport "
            "content='width=device-width,initial-scale=1'><title>Link unavailable</title>"
            "<body style='font:16px system-ui,sans-serif;max-width:32rem;margin:15vh auto;"
            f"padding:0 1rem'><p>{html.escape(message)}</p></body>")
    return ombott_ng.HTTPResponse(body=body, status=status, headers={
        "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
        "Referrer-Policy": "no-referrer"})


def _bearer() -> Optional[str]:
    h = ombott_ng.request.headers.get("Authorization") or ""
    return h[7:].strip() if h.lower().startswith("bearer ") else None


def _body() -> dict:
    try:
        body = ombott_ng.request.json
    except Exception:
        raise json_error(400, "body must be JSON")
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise json_error(400, "body must be a JSON object")
    return body


def _num(body: dict, key: str, default=None, allow_null: bool = False):
    if key not in body:
        return default
    v = body[key]
    if v is None and allow_null:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise json_error(400, f"{key} must be a number of seconds")     # NaN is valid JSON here
    return float(v)


def _str(body: dict, key: str, required: bool = False) -> Optional[str]:
    v = body.get(key)
    if v is None:
        if required:
            raise json_error(400, f"{key} is required")
        return None
    if not isinstance(v, str):
        raise json_error(400, f"{key} must be a string")
    return v


class CallerFixture(Fixture):
    """Verifies the bearer JWT and exposes `ctx.caller` (tenant-scoped), or answers 401."""

    def __init__(self, verifier: JwtVerifier, tenant_claim: str, admin_role: str,
                 require_admin: bool = False):
        self.verifier = verifier
        self.tenant_claim = tenant_claim
        self.admin_role = admin_role
        self.require_admin = require_admin

    async def atake_on(self, ctx):
        token = _bearer()
        ident = await asyncio.to_thread(self.verifier._verify_sync, token) \
            if token and self.verifier.enabled else None
        if ident is None:
            raise json_error(401, "valid bearer token required")
        tenant = ident.claims.get(self.tenant_claim)
        caller = Caller(sub=ident.sub,
                        tenant=str(tenant) if tenant not in (None, "") else None,
                        admin=ident.has_role(self.admin_role))
        if self.require_admin and not caller.admin:
            raise json_error(403, "admin role required")
        return caller


async def _call(fn, *a, **kw):
    try:
        return await asyncio.to_thread(fn, *a, **kw)
    except NotFound:
        raise json_error(404, "not found")
    except Denied as d:
        raise json_error(d.status, d.reason)


def build_app(svc: DirectService, verifier: JwtVerifier) -> DefaultApp:
    cfg = svc.cfg

    class Context(BaseContext):
        caller = CallerFixture(verifier, cfg.tenant_claim, cfg.admin_role)
        admin = CallerFixture(verifier, cfg.tenant_claim, cfg.admin_role, require_admin=True)

    ctxd = Context()
    app = DefaultApp(ctxd, name=__package__, isolated=True)
    app.default_config["render_map"][list] = jsonfy
    app.ombott.default_error_handler = _error_body

    @app.route("/healthz")
    def healthz(ctx):
        return {"ok": True}

    @app.route("/api/templates")
    @app.use(ctxd.caller)
    async def templates(ctx):
        # The release the boxes install, so a caller can pin the client to the same one.
        out = {"templates": await _call(svc.templates), "rixi_ref": cfg.rixi_ref,
               "rixi_repo": cfg.rixi_repo}
        if cfg.storage is not None:
            st = cfg.storage
            out["storage"] = {"endpoint_url": st.endpoint_url, "regions": list(st.regions),
                              "eur_per_gb_hour": st.eur_per_gb_hour,
                              "eur_per_gb_hour_onezone": st.eur_per_gb_hour_onezone,
                              "eur_per_gb_egress": st.eur_per_gb_egress}
        return out

    @app.route("/api/boxes", method="POST")
    @app.use(ctxd.caller)
    async def claim(ctx):
        body = _body()
        serve = body.get("serve")
        if serve is not None and not isinstance(serve, dict):
            raise json_error(400, "serve must be an object: {kind, model}")
        policy = body.get("policy")
        if policy is not None and not isinstance(policy, dict):
            raise json_error(400, "policy must be an object: {egress, ingress}")
        llm = body.get("llm")
        if llm is not None and not isinstance(llm, dict):
            raise json_error(400, "llm must be an object: {base_url, token}")
        volumes = body.get("volumes") or []
        if not isinstance(volumes, list) or not all(isinstance(v, str) for v in volumes):
            raise json_error(400, "volumes must be a list of volume ids")
        storage = body.get("storage")
        if storage is not None and not isinstance(storage, dict):
            raise json_error(400, "storage must be an object: {buckets?, write?}")
        require, among = body.get("require"), body.get("among")
        if require is not None and not isinstance(require, dict):
            raise json_error(400, "require must be an object, e.g. {\"gpu_ram_gb\": 40}")
        if among is not None and not (isinstance(among, list)
                                      and all(isinstance(n, str) for n in among)):
            raise json_error(400, "among must be a list of template names")
        box = await _call(svc.claim, ctx.caller, _str(body, "template"),
                          zone=_str(body, "zone"), ttl=_num(body, "ttl"),
                          idle_timeout=_num(body, "idle_timeout", default=-1, allow_null=True),
                          ssh_key=_str(body, "ssh_key"), serve=serve, policy=policy, llm=llm,
                          volumes=volumes, on_idle=_str(body, "on_idle") or "release",
                          require=require, among=among, storage=storage,
                          unprivileged=body.get("unprivileged", False))
        out = box.public(svc.clock())
        key = getattr(box, "endpoint_key", None)
        if key:
            # Shown once: the gateway keeps no copy, only the box has it.
            out["endpoint_key"] = key
            out["endpoint_url"] = f"https://{box.hostname}/v1"
        ombott_ng.response.status = 202
        return out

    @app.route("/api/boxes")
    @app.use(ctxd.caller)
    async def boxes(ctx):
        q = ombott_ng.request.query
        live = q.get("live", "") in ("1", "true", "yes")
        rows = await _call(svc.list, ctx.caller, q.get("tenant") or None, live_only=live)
        return {"boxes": [b.public(svc.clock()) for b in rows]}

    @app.route("/api/boxes/<box_id>")
    @app.use(ctxd.caller)
    async def box(ctx, box_id):
        return (await _call(svc.get, ctx.caller, box_id)).public(svc.clock())

    @app.route("/api/boxes/<box_id>", method="DELETE")
    @app.use(ctxd.caller)
    async def release(ctx, box_id):
        box = await _call(svc.release, box_id, "released", caller=ctx.caller)
        return box.public(svc.clock())

    @app.route("/api/boxes/<box_id>/revoke", method="POST")
    @app.use(ctxd.caller)
    async def revoke(ctx, box_id):
        await _call(svc.revoke, ctx.caller, box_id, _str(_body(), "jti", required=True))
        return {"revoked": True}

    @app.route("/api/boxes/<box_id>/stop", method="POST")
    @app.use(ctxd.caller)
    async def stop(ctx, box_id):
        return (await _call(svc.stop_box, ctx.caller, box_id)).public(svc.clock())

    @app.route("/api/boxes/<box_id>/start", method="POST")
    @app.use(ctxd.caller)
    async def start(ctx, box_id):
        return (await _call(svc.start_box, ctx.caller, box_id)).public(svc.clock())

    @app.route("/api/volumes", method="POST")
    @app.use(ctxd.caller)
    async def create_volume(ctx):
        body = _body()
        v = await _call(svc.create_volume, ctx.caller, body.get("name"), body.get("size_gb"),
                        _str(body, "zone"))
        ombott_ng.response.status = 202
        return v.public()

    @app.route("/api/volumes")
    @app.use(ctxd.caller)
    async def volumes(ctx):
        return {"volumes": [v.public() for v in await _call(svc.list_volumes, ctx.caller)]}

    @app.route("/api/volumes/<volume_id>", method="DELETE")
    @app.use(ctxd.caller)
    async def delete_volume(ctx, volume_id):
        return (await _call(svc.delete_volume, ctx.caller, volume_id)).public()

    @app.route("/api/usage")
    @app.use(ctxd.caller)
    async def usage(ctx):
        q = ombott_ng.request.query
        try:
            since = float(q.get("since", 0) or 0)
        except ValueError:
            raise json_error(400, "since must be a unix timestamp")
        rows = await _call(svc.usage, ctx.caller, since, q.get("tenant") or None)
        vols = await _call(svc.volume_usage, ctx.caller, since, q.get("tenant") or None)
        out = {"now": svc.clock(), "usage": rows, "volumes": vols}
        if svc.storage is not None:
            out["storage"] = await _call(svc.storage.usage, ctx.caller, since,
                                         q.get("tenant") or None)
        return out

    def _storage():
        if svc.storage is None:
            raise json_error(404, "this gateway offers no storage")
        return svc.storage

    def _bview(b) -> dict:
        return {**b.public(), "public_url": _storage().public_url(b) if b.public_read else None}

    @app.route("/api/buckets", method="POST")
    @app.use(ctxd.caller)
    async def create_bucket(ctx):
        body = _body()
        days = body.get("expire_days")
        b = await _call(_storage().create_bucket, ctx.caller, _str(body, "name", required=True),
                        _str(body, "region"), days)
        ombott_ng.response.status = 201
        return _bview(b)

    @app.route("/api/buckets")
    @app.use(ctxd.caller)
    async def buckets(ctx):
        st = _storage()
        rows = await _call(st.list_buckets, ctx.caller,
                           ombott_ng.request.query.get("tenant") or None)
        return {"buckets": [_bview(b) for b in rows], "endpoint_url": st.st.endpoint_url,
                "regions": list(st.st.regions)}

    @app.route("/api/buckets/<bucket_id>")
    @app.use(ctxd.caller)
    async def bucket(ctx, bucket_id):
        return _bview(await _call(_storage().get_bucket, ctx.caller, bucket_id))

    @app.route("/api/buckets/<bucket_id>", method="PATCH")
    @app.use(ctxd.caller)
    async def patch_bucket(ctx, bucket_id):
        body = _body()
        st = _storage()
        known = {"expire_days", "public", "public_cap_gb", "cors_origins", "public_blocked"}
        if not body or set(body) - known:
            raise json_error(400, "can change: " + ", ".join(sorted(known)))
        b = None
        if "public_blocked" in body:
            b = await _call(st.block_public, ctx.caller, bucket_id, body["public_blocked"])
        if "expire_days" in body:
            b = await _call(st.set_expiry, ctx.caller, bucket_id, body["expire_days"])
        if "cors_origins" in body:
            b = await _call(st.set_cors, ctx.caller, bucket_id, body["cors_origins"])
        if "public" in body or "public_cap_gb" in body:
            cur = b or await _call(st.get_bucket, ctx.caller, bucket_id)
            b = await _call(st.set_public, ctx.caller, bucket_id,
                            body.get("public", bool(cur.public_read)), body.get("public_cap_gb"))
        return _bview(b)

    @app.route("/api/buckets/<bucket_id>", method="DELETE")
    @app.use(ctxd.caller)
    async def delete_bucket(ctx, bucket_id):
        force = ombott_ng.request.query.get("force", "") in ("1", "true", "yes")
        return _bview(await _call(_storage().delete_bucket, ctx.caller, bucket_id, force))

    @app.route("/api/buckets/<bucket_id>/objects")
    @app.use(ctxd.caller)
    async def objects(ctx, bucket_id):
        q = ombott_ng.request.query
        try:
            max_keys = int(q.get("max_keys") or 200)
        except ValueError:
            raise json_error(400, "max_keys must be a number")
        return await _call(_storage().list_objects, ctx.caller, bucket_id, q.get("prefix") or "",
                           q.get("token") or None, max_keys)

    @app.route("/api/buckets/<bucket_id>/presign", method="POST")
    @app.use(ctxd.caller)
    async def presign(ctx, bucket_id):
        body = _body()
        inline = body.get("inline", False)
        if not isinstance(inline, bool):
            raise json_error(400, "inline must be true or false")
        return await _call(_storage().presign, ctx.caller, bucket_id,
                           _str(body, "op", required=True), body.get("key"),
                           _str(body, "upload_id"), body.get("part"), _str(body, "filename"),
                           inline=inline)

    @app.route("/api/buckets/<bucket_id>/shares", method="POST")
    @app.use(ctxd.caller)
    async def create_share(ctx, bucket_id):
        body = _body()
        out = await _call(_storage().create_share, ctx.caller, bucket_id, body.get("key"),
                          body.get("hours"), _str(body, "filename"), body.get("max_downloads"))
        ombott_ng.response.status = 201
        return out

    @app.route("/api/shares")
    @app.use(ctxd.caller)
    async def shares(ctx):
        q = ombott_ng.request.query
        return {"shares": await _call(_storage().list_shares, ctx.caller,
                                      q.get("bucket") or None, q.get("token") or None)}

    @app.route("/api/storage")
    @app.use(ctxd.caller)
    async def storage_info(ctx):
        return _storage().info()

    @app.route("/api/shares/<share_id>", method="DELETE")
    @app.use(ctxd.caller)
    async def revoke_share(ctx, share_id):
        return await _call(_storage().revoke_share, ctx.caller, share_id)

    @app.route("/s/<token>")
    async def open_share(ctx, token):
        try:
            url = await asyncio.to_thread(_storage().open_share, token)
        except NotFound:
            return _page(404, "This link does not exist.")
        except Denied as d:
            return _page(d.status, d.reason)
        return ombott_ng.HTTPResponse(status=302, headers={
            "Location": url, "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @app.route("/api/storage/boxes")
    @app.use(ctxd.caller)
    async def storage_boxes(ctx):
        return {"boxes": await _call(_storage().box_summary, ctx.caller)}

    @app.route("/api/boxes/<box_id>/objects")
    @app.use(ctxd.caller)
    async def box_objects(ctx, box_id):
        q = ombott_ng.request.query
        try:
            before = float(q["before"]) if q.get("before") else None
            limit = int(q.get("limit") or 200)
        except ValueError:
            raise json_error(400, "before and limit must be numbers")
        return await _call(_storage().box_objects, ctx.caller, box_id, before, limit)

    @app.route("/api/buckets/<bucket_id>/delete-objects", method="POST")
    @app.use(ctxd.caller)
    async def delete_objects(ctx, bucket_id):
        body = _body()
        keys, prefixes = body.get("keys") or [], body.get("prefixes") or []
        if not isinstance(keys, list) or not isinstance(prefixes, list):
            raise json_error(400, "keys and prefixes must be lists")
        if not keys and not prefixes:
            raise json_error(400, "nothing to delete")
        return await _call(_storage().delete_objects, ctx.caller, bucket_id, keys, prefixes)

    @app.route("/api/s3-keys", method="POST")
    @app.use(ctxd.caller)
    async def create_s3_key(ctx):
        body = _body()
        bks = body.get("buckets")
        write = body.get("write", True)
        if not isinstance(write, bool):
            raise json_error(400, "write must be true or false")
        ttl, subject = body.get("ttl"), body.get("subject")
        st = _storage()
        k, secret = await _call(st.create_key, ctx.caller, _str(body, "name", required=True),
                                bks, write, ttl, subject)
        ombott_ng.response.status = 201
        # The secret is shown here once; the gateway keeps it only encrypted, for checking.
        return {**k.public(), "secret_key": secret, "endpoint_url": st.st.endpoint_url,
                "region": st.st.regions[0]}

    @app.route("/api/s3-keys")
    @app.use(ctxd.caller)
    async def s3_keys(ctx):
        rows = await _call(_storage().list_keys, ctx.caller)
        return {"keys": [k.public() for k in rows]}

    @app.route("/api/s3-keys/<access_key>", method="DELETE")
    @app.use(ctxd.caller)
    async def revoke_s3_key(ctx, access_key):
        return (await _call(_storage().revoke_key, ctx.caller, access_key)).public()

    @app.route("/api/tenants/<tenant>/stop", method="POST")
    @app.use(ctxd.admin)
    async def stop_tenant(ctx, tenant):
        return {"released": [b.id for b in await _call(svc.stop_tenant, tenant)]}

    @app.route("/gw/heartbeat", method="POST")
    async def heartbeat(ctx):
        body = _body()

        def count(name):
            v = body.get(name, 0)
            if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 10 ** 9:
                # a box is its tenant's machine: what it reports must fit the columns it goes into
                raise json_error(400, f"{name} must be an integer from 0 to 1e9")
            return v

        resolvers = body.get("resolvers")
        if resolvers is not None and not (isinstance(resolvers, list) and len(resolvers) <= 8
                                          and all(isinstance(r, str) and len(r) <= 64
                                                  for r in resolvers)):
            raise json_error(400, "resolvers must be a list of addresses")
        return await _call(svc.heartbeat, _str(body, "box_id", required=True), _bearer() or "",
                           count("active_tasks"), bool(body.get("tls_ready")),
                           requests=count("requests"),
                           model_ready=bool(body.get("model_ready")), resolvers=resolvers)

    app.mount()
    return app


def asgi(app: DefaultApp):
    """A plain ASGI3 callable for uvicorn (a bound method trips its ASGI2/3 autodetection)."""
    inner = app.asgi

    async def application(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        await inner(scope, receive, send)
    return application
