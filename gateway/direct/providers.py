"""Compute providers for direct mode.

A provider creates one box, destroys it, and lists every box it manages. Everything is found by
cloud-side TAGS (`rixi-managed`, `rixi-box=<id>`, `rixi-tenant=<t>`), never by ids kept only in
memory, so a crash mid-create still leaves something the reconciler can find and remove.

`create()` calls `on_ip(ip)` after the public IP exists but before the box boots, so the caller can
publish DNS first — the box requests its TLS certificate on boot and needs its name to resolve.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

log = logging.getLogger("rixi.direct.providers")

MANAGED_TAG = "rixi-managed"


def box_tags(box_id: str, tenant: str) -> List[str]:
    return [MANAGED_TAG, f"rixi-box={box_id}", f"rixi-tenant={tenant}"]


def box_id_from_tags(tags) -> Optional[str]:
    for t in tags or ():
        if t.startswith("rixi-box="):
            return t.split("=", 1)[1]
    return None


class ProviderError(Exception):
    pass


class OutOfStock(ProviderError):
    """The cloud has none of this instance type free in that zone right now."""


@dataclass
class BoxSpec:
    box_id: str
    tenant: str
    instance_type: str
    zone: str
    image: str
    user_data: str
    root_volume_gb: Optional[int] = None
    dedicated_firewall: bool = False     # a policy will be applied to this box's own firewall
    volumes: List[str] = field(default_factory=list)   # provider ids of persistent volumes to attach


@dataclass
class Created:
    provider_id: str
    ip: str
    firewall_id: Optional[str] = None


@dataclass
class Managed:
    """Something the provider holds for a box — a server, or a leftover IP or firewall."""
    box_id: Optional[str]
    zone: str
    kind: str          # "server" | "ip" | "firewall"
    id: str


class DummyProvider:
    """In-memory provider for tests and local runs. Mirrors the tag semantics of a real cloud."""

    name = "dummy"
    holds_public_ip = False
    supports_firewall = True

    def __init__(self, fail_create: bool = False, out_of_stock=()):
        self.fail_create = fail_create
        self.out_of_stock = set(out_of_stock)       # zones that have nothing free
        self.servers: Dict[str, dict] = {}
        self._n = 0
        self._lock = threading.Lock()      # boxes are created from a worker pool
        self.firewalls: Dict[str, object] = {}     # box id -> the compiled policy applied
        self.volumes: Dict[str, dict] = {}         # provider id -> {zone, size_gb, tags, server}

    def create(self, spec: BoxSpec, on_ip: Callable[[str], None]) -> Created:
        with self._lock:
            self._n += 1
            n = self._n
        ip = f"192.0.2.{n}"
        on_ip(ip)
        if self.fail_create:
            raise ProviderError("dummy: create failed")
        sid = f"srv-{n}"
        if spec.zone in self.out_of_stock:
            # like Scaleway: the server exists, powering it on is what fails
            self.servers[sid] = {"zone": spec.zone, "tags": box_tags(spec.box_id, spec.tenant),
                                 "user_data": spec.user_data, "type": spec.instance_type,
                                 "state": "stopped", "volumes": []}
            raise OutOfStock(f"dummy: {spec.instance_type} is out of stock in {spec.zone}")
        for vid in spec.volumes:
            vol = self.volumes.get(vid)
            if vol is None or vol["zone"] != spec.zone or vol["server"]:
                raise ProviderError(f"dummy: volume {vid} cannot be attached")
            vol["server"] = sid
        self.servers[sid] = {"zone": spec.zone, "tags": box_tags(spec.box_id, spec.tenant),
                             "user_data": spec.user_data, "type": spec.instance_type,
                             "state": "running", "volumes": list(spec.volumes)}
        return Created(provider_id=sid, ip=ip,
                       firewall_id=f"fw-{spec.box_id}" if spec.dedicated_firewall else None)

    def apply_firewall(self, box_id: str, zone: str, compiled) -> None:
        self.firewalls[box_id] = compiled

    def _box_servers(self, box_id: str, zone: str) -> List[str]:
        return [s for s, v in self.servers.items()
                if box_id_from_tags(v["tags"]) == box_id and v["zone"] == zone]

    def destroy(self, box_id: str, zone: str) -> None:
        for sid in self._box_servers(box_id, zone):
            for vol in self.volumes.values():          # persistent volumes are detached, kept
                if vol["server"] == sid:
                    vol["server"] = None
            del self.servers[sid]
        self.firewalls.pop(box_id, None)

    def stop(self, box_id: str, zone: str) -> None:
        for sid in self._box_servers(box_id, zone):
            self.servers[sid]["state"] = "stopped"

    def start(self, box_id: str, zone: str) -> None:
        for sid in self._box_servers(box_id, zone):
            self.servers[sid]["state"] = "running"

    def create_volume(self, volume_id: str, tenant: str, name: str, zone: str,
                      size_gb: int) -> str:
        pid = f"vol-{volume_id}"
        self.volumes[pid] = {"zone": zone, "size_gb": size_gb, "server": None,
                             "tags": [MANAGED_TAG, f"rixi-volume={volume_id}",
                                      f"rixi-tenant={tenant}"]}
        return pid

    def delete_volume(self, volume_id: str, zone: str) -> None:
        for pid in [p for p, v in self.volumes.items()
                    if f"rixi-volume={volume_id}" in v["tags"] and v["zone"] == zone]:
            if self.volumes[pid]["server"]:
                raise ProviderError("dummy: volume is attached")
            del self.volumes[pid]

    def list_managed(self, zones) -> List[Managed]:
        return [Managed(box_id_from_tags(v["tags"]), v["zone"], "server", sid)
                for sid, v in self.servers.items() if v["zone"] in zones]


class ScalewayProvider:
    """Scaleway Instances over the public API (no OpenTofu, no local state).

    Boxes get a routed IPv4, a zone-wide `rixi-direct` security group (80/443/22 in, outbound SMTP
    blocked), and cloud-init user-data. Use a dedicated Scaleway project with no project SSH keys:
    Scaleway injects every project key into new instances.
    """

    name = "scaleway"
    holds_public_ip = True       # every box gets a flexible IPv4 of its own (create), billed while it exists
    supports_firewall = True
    API = "https://api.scaleway.com"
    SG_NAME = "rixi-direct"

    def __init__(self, secret_key: str, project_id: str, session=None,
                 poll_interval: float = 3.0, poll_timeout: float = 300.0):
        if not secret_key or not project_id:
            raise ValueError("scaleway provider needs secret_key and project_id")
        import requests
        self.project_id = project_id
        self.s = session or requests.Session()
        self.s.headers.update({"X-Auth-Token": secret_key})
        self.poll_interval = poll_interval
        self.poll_timeout = poll_timeout
        self._sg: Dict[str, str] = {}

    # -- http -------------------------------------------------------------
    def _call(self, method: str, path: str, ok=(200, 201, 202, 204), **kw):
        r = self.s.request(method, self.API + path, timeout=30, **kw)
        if r.status_code not in ok:
            msg = f"scaleway {method} {path} → {r.status_code}: {r.text[:300]}"
            raise (OutOfStock if r.status_code == 412 and "out_of_stock" in r.text
                   else ProviderError)(msg)
        return r.json() if r.content and r.headers.get("content-type", "").startswith(
            "application/json") else {}

    def _inst(self, zone: str) -> str:
        return f"/instance/v1/zones/{zone}"

    # -- lookups ----------------------------------------------------------
    def resolve_image(self, label: str, zone: str, instance_type: str) -> str:
        if len(label) == 36 and label.count("-") == 4:
            return label                                   # already an image id
        d = self._call("GET", "/marketplace/v2/local-images",
                       params={"image_label": label, "zone": zone, "type": "instance_sbs"})
        for img in d.get("local_images", []):
            if instance_type in img.get("compatible_commercial_types", []):
                return img["id"]
        raise ProviderError(f"no {label!r} image for {instance_type} in {zone}")

    def security_group(self, zone: str) -> str:
        if zone in self._sg:
            return self._sg[zone]
        d = self._call("GET", f"{self._inst(zone)}/security_groups",
                       params={"name": self.SG_NAME, "project": self.project_id})
        found = [g for g in d.get("security_groups", []) if g.get("name") == self.SG_NAME]
        if found:
            sg = found[0]["id"]
        else:
            sg = self._call("POST", f"{self._inst(zone)}/security_groups", json={
                "name": self.SG_NAME, "project": self.project_id, "stateful": True,
                "inbound_default_policy": "drop", "outbound_default_policy": "accept",
                "description": "rixi direct-mode boxes: https + acme + ssh in, no smtp out",
                "tags": [MANAGED_TAG]})["security_group"]["id"]
            rules = [("inbound", "accept", p) for p in (80, 443, 22)]
            rules += [("outbound", "drop", p) for p in (25, 465, 587)]
            for direction, action, port in rules:
                self._call("POST", f"{self._inst(zone)}/security_groups/{sg}/rules", json={
                    "protocol": "TCP", "direction": direction, "action": action,
                    "ip_range": "0.0.0.0/0", "dest_port_from": port})
        self._sg[zone] = sg
        return sg

    # -- lifecycle --------------------------------------------------------
    def create(self, spec: BoxSpec, on_ip: Callable[[str], None]) -> Created:
        z = self._inst(spec.zone)
        tags = box_tags(spec.box_id, spec.tenant)
        image = self.resolve_image(spec.image, spec.zone, spec.instance_type)
        # A policed box gets a group of its own (bootstrap-permissive until the policy is
        # applied at ready); every other box shares the zone-wide one.
        sg = self.box_security_group(spec) if spec.dedicated_firewall else \
            self.security_group(spec.zone)
        ip = self._call("POST", f"{z}/ips", json={
            "project": self.project_id, "type": "routed_ipv4", "tags": tags})["ip"]
        on_ip(ip["address"])
        body = {"name": f"rixi-{spec.box_id}", "commercial_type": spec.instance_type,
                "image": image, "project": self.project_id, "tags": tags,
                "public_ips": [ip["id"]], "security_group": sg, "dynamic_ip_required": False}
        if spec.root_volume_gb:
            body["volumes"] = {"0": {"size": int(spec.root_volume_gb) * 10**9,
                                     "volume_type": "sbs_volume"}}
        for i, vid in enumerate(spec.volumes, start=1):
            body.setdefault("volumes", {})[str(i)] = {"id": vid, "volume_type": "sbs_volume"}
        server = self._call("POST", f"{z}/servers", json=body)["server"]
        self._call("PATCH", f"{z}/servers/{server['id']}/user_data/cloud-init",
                   data=spec.user_data.encode(), headers={"Content-Type": "text/plain"})
        self._call("POST", f"{z}/servers/{server['id']}/action", json={"action": "poweron"})
        return Created(provider_id=server["id"], ip=ip["address"],
                       firewall_id=sg if spec.dedicated_firewall else None)

    def box_security_group(self, spec: BoxSpec) -> str:
        z = self._inst(spec.zone)
        sg = self._call("POST", f"{z}/security_groups", json={
            "name": f"rixi-box-{spec.box_id}", "project": self.project_id, "stateful": True,
            "inbound_default_policy": "drop", "outbound_default_policy": "accept",
            "description": "rixi: this box's own firewall; its policy is applied when it is ready",
            "tags": box_tags(spec.box_id, spec.tenant)})["security_group"]["id"]
        # While it installs itself the box needs the internet, so outbound is still open — and
        # for exactly that reason nobody gets a shell on it yet: SSH opens with the policy
        # (which also says who may reach it), not before.
        rules = [{"protocol": "TCP", "direction": "inbound", "action": "accept",
                  "ip_range": "0.0.0.0/0", "dest_port_from": p} for p in (80, 443)]
        rules += [{"protocol": "TCP", "direction": "outbound", "action": "drop",
                   "ip_range": "0.0.0.0/0", "dest_port_from": p} for p in (25, 465, 587)]
        self._set_rules(spec.zone, sg, rules)
        return sg

    def _box_groups(self, zone: str, box_id: str) -> List[dict]:
        d = self._call("GET", f"{self._inst(zone)}/security_groups",
                       params={"tags": f"rixi-box={box_id}", "project": self.project_id})
        return [g for g in d.get("security_groups", [])
                if f"rixi-box={box_id}" in (g.get("tags") or [])]

    def _set_rules(self, zone: str, sg: str, rules: List[dict]) -> None:
        """Replace every rule in one call, so a box is never left half-applied."""
        for i, r in enumerate(rules, start=1):
            r.setdefault("position", i)
            r.setdefault("editable", True)
            if r.get("protocol") == "ANY":
                r.pop("dest_port_from", None)
                r.pop("dest_port_to", None)
        self._call("PUT", f"{self._inst(zone)}/security_groups/{sg}/rules", json={"rules": rules})

    def apply_firewall(self, box_id: str, zone: str, compiled) -> None:
        groups = self._box_groups(zone, box_id)
        if not groups:
            raise ProviderError(f"box {box_id} has no firewall of its own")
        sg = groups[0]["id"]
        rules = []
        for r in compiled.rules:
            rule = {"protocol": r.protocol, "direction": r.direction, "action": r.action,
                    "ip_range": r.cidr}
            if r.port_from is not None:
                rule["dest_port_from"] = r.port_from
                if r.port_to is not None and r.port_to != r.port_from:
                    rule["dest_port_to"] = r.port_to
            rules.append(rule)
        self._set_rules(zone, sg, rules)
        self._call("PATCH", f"{self._inst(zone)}/security_groups/{sg}", json={
            "inbound_default_policy": compiled.inbound_default,
            "outbound_default_policy": compiled.outbound_default})

    def _servers(self, zone: str, tag: str) -> List[dict]:
        out, page = [], 1
        while True:
            d = self._call("GET", f"{self._inst(zone)}/servers",
                           params={"tags": tag, "per_page": 100, "page": page})
            batch = d.get("servers", [])
            out.extend(batch)
            if len(batch) < 100:
                return out
            page += 1

    def _ips(self, zone: str, tag: str) -> List[dict]:
        d = self._call("GET", f"{self._inst(zone)}/ips",
                       params={"tags": tag, "per_page": 100, "project": self.project_id})
        return d.get("ips", [])

    def destroy(self, box_id: str, zone: str) -> None:
        """Idempotent: removes whatever still exists for this box — server, block volumes, IP."""
        z = self._inst(zone)
        tag = f"rixi-box={box_id}"
        for srv in self._servers(zone, tag):
            sbs = [v["id"] for v in (srv.get("volumes") or {}).values()
                   if v.get("volume_type") == "sbs_volume"]
            keep = self._persistent(zone, sbs)
            if keep:
                # Deleting a server deletes the volumes attached to it: take persistent volumes
                # off first. Detaching needs the server stopped.
                self._power(zone, srv, "poweroff", "stopped")
                for vid in keep:
                    self._call("POST", f"{z}/servers/{srv['id']}/detach-volume",
                               json={"volume_id": vid}, ok=(200, 201, 202, 204, 404))
                sbs = [v for v in sbs if v not in keep]
                srv = self._call("GET", f"{z}/servers/{srv['id']}")["server"]
            if srv.get("state") in ("running", "stopped in place", "starting"):
                self._call("POST", f"{z}/servers/{srv['id']}/action", json={"action": "terminate"},
                           ok=(200, 201, 202, 204, 404))
            else:
                self._call("DELETE", f"{z}/servers/{srv['id']}", ok=(204, 404))
            self._wait_gone(zone, srv["id"])
            for vid in sbs:
                self._call("DELETE", f"/block/v1alpha1/zones/{zone}/volumes/{vid}",
                           ok=(204, 404))
        for ip in self._ips(zone, tag):
            self._call("DELETE", f"{z}/ips/{ip['id']}", ok=(204, 404))
        # the box's own firewall can only go once no server uses it
        for g in self._box_groups(zone, box_id):
            self._call("DELETE", f"{z}/security_groups/{g['id']}", ok=(204, 404))

    # -- persistence ------------------------------------------------------
    def _block(self, zone: str) -> str:
        return f"/block/v1alpha1/zones/{zone}"

    def _persistent(self, zone: str, sbs_ids: List[str]) -> List[str]:
        """Which of these block volumes are persistent rixi volumes (never deleted with a box)."""
        keep = []
        for vid in sbs_ids:
            try:
                v = self._call("GET", f"{self._block(zone)}/volumes/{vid}")
            except ProviderError:
                continue
            if any(str(t).startswith("rixi-volume=") for t in v.get("tags") or []):
                keep.append(vid)
        return keep

    def _power(self, zone: str, srv: dict, action: str, want: str) -> None:
        z = self._inst(zone)
        if srv.get("state") == want:
            return
        self._call("POST", f"{z}/servers/{srv['id']}/action", json={"action": action},
                   ok=(200, 201, 202, 204))
        deadline = time.monotonic() + self.poll_timeout
        while time.monotonic() < deadline:
            state = self._call("GET", f"{z}/servers/{srv['id']}")["server"].get("state")
            if state == want:
                return
            time.sleep(self.poll_interval)
        raise ProviderError(f"server {srv['id']} did not become {want} in time")

    def stop(self, box_id: str, zone: str) -> None:
        """Power off: compute billing stops; disks, IP and firewall stay."""
        for srv in self._servers(zone, f"rixi-box={box_id}"):
            self._power(zone, srv, "poweroff", "stopped")

    def start(self, box_id: str, zone: str) -> None:
        for srv in self._servers(zone, f"rixi-box={box_id}"):
            self._call("POST", f"{self._inst(zone)}/servers/{srv['id']}/action",
                       json={"action": "poweron"}, ok=(200, 201, 202, 204))

    def create_volume(self, volume_id: str, tenant: str, name: str, zone: str,
                      size_gb: int) -> str:
        v = self._call("POST", f"{self._block(zone)}/volumes", json={
            "name": f"rixi-vol-{volume_id}", "project_id": self.project_id,
            "from_empty": {"size": int(size_gb) * 10**9}, "perf_iops": 5000,
            "tags": [MANAGED_TAG, f"rixi-volume={volume_id}", f"rixi-tenant={tenant}"]})
        deadline = time.monotonic() + self.poll_timeout
        while v.get("status") != "available" and time.monotonic() < deadline:
            time.sleep(self.poll_interval)
            v = self._call("GET", f"{self._block(zone)}/volumes/{v['id']}")
        if v.get("status") != "available":
            raise ProviderError(f"volume {v['id']} is {v.get('status')}, not available")
        return v["id"]

    def delete_volume(self, volume_id: str, zone: str) -> None:
        d = self._call("GET", f"{self._block(zone)}/volumes",
                       params={"tags": f"rixi-volume={volume_id}", "project_id": self.project_id})
        for v in d.get("volumes", []):
            if f"rixi-volume={volume_id}" in (v.get("tags") or []):
                self._call("DELETE", f"{self._block(zone)}/volumes/{v['id']}", ok=(204, 404))

    def _wait_gone(self, zone: str, server_id: str) -> None:
        deadline = time.monotonic() + self.poll_timeout
        while time.monotonic() < deadline:
            r = self.s.request("GET", f"{self.API}{self._inst(zone)}/servers/{server_id}",
                               timeout=30)
            if r.status_code == 404:
                return
            time.sleep(self.poll_interval)
        raise ProviderError(f"server {server_id} still exists after {self.poll_timeout:.0f}s")

    def list_managed(self, zones) -> List[Managed]:
        out: List[Managed] = []
        for zone in zones:
            servers = self._servers(zone, MANAGED_TAG)
            attached = set()
            for srv in servers:
                out.append(Managed(box_id_from_tags(srv.get("tags")), zone, "server", srv["id"]))
                attached.update(ip["id"] for ip in srv.get("public_ips") or [])
            for ip in self._ips(zone, MANAGED_TAG):
                if ip["id"] not in attached:
                    out.append(Managed(box_id_from_tags(ip.get("tags")), zone, "ip", ip["id"]))
            in_use = {(srv.get("security_group") or {}).get("id") for srv in servers}
            d = self._call("GET", f"{self._inst(zone)}/security_groups",
                           params={"tags": MANAGED_TAG, "project": self.project_id})
            for g in d.get("security_groups", []):
                box_id = box_id_from_tags(g.get("tags"))
                if box_id and g["id"] not in in_use:
                    out.append(Managed(box_id, zone, "firewall", g["id"]))
        return out


# ── DNS ──────────────────────────────────────────────────────────────────

@dataclass
class NullDns:
    """No DNS management: the operator points a wildcard at nothing and boxes are reached by IP."""
    def set_a(self, fqdn: str, ip: str) -> None:
        return None

    def delete_a(self, fqdn: str) -> None:
        return None

    def wait_published(self, fqdn: str, ip: str, timeout: float = 180.0) -> bool:
        return True


@dataclass
class DummyDns:
    records: Dict[str, str] = field(default_factory=dict)
    published: list = field(default_factory=list)

    def set_a(self, fqdn: str, ip: str) -> None:
        self.records[fqdn] = ip

    def delete_a(self, fqdn: str) -> None:
        self.records.pop(fqdn, None)

    def wait_published(self, fqdn: str, ip: str, timeout: float = 180.0) -> bool:
        self.published.append((fqdn, ip))
        return self.records.get(fqdn) == ip


class ScalewayDns:
    """A records in a Scaleway Domains zone. `zone` is the DNS zone (e.g. example.com)."""

    API = "https://api.scaleway.com/domain/v2beta1"

    def __init__(self, secret_key: str, zone: str, ttl: int = 60, session=None):
        import requests
        self.zone = zone.strip(".")
        self.ttl = ttl
        self.s = session or requests.Session()
        self.s.headers.update({"X-Auth-Token": secret_key})

    def _name(self, fqdn: str) -> str:
        fqdn = fqdn.strip(".")
        if not fqdn.endswith("." + self.zone):
            raise ProviderError(f"{fqdn} is not inside DNS zone {self.zone}")
        return fqdn[: -len(self.zone) - 1]

    def _patch(self, change: dict) -> None:
        r = self.s.request("PATCH", f"{self.API}/dns-zones/{self.zone}/records", timeout=30,
                           json={"changes": [change], "return_all_records": False})
        if r.status_code not in (200, 204):
            raise ProviderError(f"scaleway dns → {r.status_code}: {r.text[:300]}")

    def set_a(self, fqdn: str, ip: str) -> None:
        name = self._name(fqdn)
        self._patch({"set": {"id_fields": {"name": name, "type": "A"},
                             "records": [{"name": name, "type": "A", "data": ip,
                                          "ttl": self.ttl}]}})

    def delete_a(self, fqdn: str) -> None:
        self._patch({"delete": {"id_fields": {"name": self._name(fqdn), "type": "A"}}})

    def wait_published(self, fqdn: str, ip: str, timeout: float = 180.0) -> bool:
        """Block until EVERY authoritative nameserver answers `fqdn` with `ip`.

        A zone with a wildcard turns "not published yet" into a *wrong* answer rather than
        a missing one: the box's name resolves to whatever the wildcard points at, the ACME
        challenge is served by that host instead, and the failure is cached for the
        wildcard's TTL. Scaleway's own nameservers have been observed disagreeing for
        minutes after a write, so wait for all of them before the box boots and asks for a
        certificate. Returns False on timeout; the caller decides whether to continue.
        """
        try:
            import dns.resolver
        except ImportError:
            log.warning("dnspython is not installed; not waiting for DNS publication")
            return True
        try:
            servers = [str(r.target).rstrip(".")
                       for r in dns.resolver.resolve(self.zone, "NS")]
            addrs = []
            for ns in servers:
                addrs.extend(str(a) for a in dns.resolver.resolve(ns, "A"))
        except Exception as exc:
            log.warning("cannot list nameservers for %s: %s", self.zone, exc)
            return True
        deadline = time.monotonic() + timeout
        pending = set(addrs)
        while pending and time.monotonic() < deadline:
            for addr in list(pending):
                r = dns.resolver.Resolver(configure=False)
                r.nameservers = [addr]
                r.lifetime = r.timeout = 5.0
                try:
                    if ip in {str(a) for a in r.resolve(fqdn, "A")}:
                        pending.discard(addr)
                except Exception:
                    pass
            if pending:
                time.sleep(3)
        if pending:
            log.warning("%s: %d/%d nameservers still do not serve %s",
                        fqdn, len(pending), len(addrs), ip)
            return False
        return True
