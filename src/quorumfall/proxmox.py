"""Build an inventory from the Proxmox VE API. Read-only: every call is a GET."""

from __future__ import annotations

import ipaddress
import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any, Protocol

from quorumfall.lldp import Neighbour

_DISK_KEY = re.compile(r"^(?:scsi|virtio|sata|ide|efidisk|tpmstate|rootfs|mp)\d*$")
_NET_KEY = re.compile(r"^net\d+$")
_LOCAL_TYPES = {"dir", "lvm", "lvmthin", "zfspool", "btrfs"}
UNKNOWN_SWITCH = "unknown-switch"


class ProxmoxError(RuntimeError):
    pass


class Api(Protocol):
    def get(self, path: str) -> Any: ...


class HttpApi:
    def __init__(
        self,
        url: str,
        token: str,
        *,
        ca_file: str | None = None,
        insecure: bool = False,
        timeout: float = 20,
    ) -> None:
        parts = urllib.parse.urlsplit(url if "://" in url else f"https://{url}")
        if parts.scheme != "https":
            raise ProxmoxError("the API URL must use https, so the token is never sent in clear")
        port = parts.port or 8006
        host = f"[{parts.hostname}]" if ":" in (parts.hostname or "") else parts.hostname
        self.base = f"https://{host}:{port}/api2/json"
        self._token = token
        self._timeout = timeout
        self._ssl = ssl.create_default_context(cafile=ca_file)
        if insecure:
            self._ssl.check_hostname = False
            self._ssl.verify_mode = ssl.CERT_NONE

    def get(self, path: str) -> Any:
        request = urllib.request.Request(
            self.base + path, headers={"Authorization": f"PVEAPIToken={self._token}"}
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout, context=self._ssl) as reply:
                return json.load(reply)["data"]
        except urllib.error.HTTPError as exc:
            raise ProxmoxError(f"GET {path}: HTTP {exc.code} {exc.reason}") from exc
        except (OSError, ValueError, KeyError) as exc:
            raise ProxmoxError(f"GET {path}: {exc}") from exc


class Discovery:
    """Collects what the API knows, and records what it could not learn."""

    def __init__(self, api: Api, neighbours: Mapping[str, list[Neighbour]] | None = None) -> None:
        self.api = api
        self.neighbours = neighbours or {}
        self.notes: list[str] = []

    def _optional(self, path: str, default: Any) -> Any:
        try:
            return self.api.get(path) or default
        except ProxmoxError as exc:
            self.notes.append(f"skipped {exc}")
            return default

    def run(self) -> dict[str, Any]:
        resources = self.api.get("/cluster/resources")
        status = self.api.get("/cluster/status")
        nodes = sorted(r["node"] for r in resources if r["type"] == "node")
        members = {m["name"]: m for m in self._optional("/cluster/config/nodes", []) if "name" in m}
        maxmem = {r["node"]: r.get("maxmem", 0) for r in resources if r["type"] == "node"}

        ifaces = {n: self._optional(f"/nodes/{n}/network", []) for n in nodes}
        switches: dict[str, dict[str, Any]] = {}
        hosts: dict[str, dict[str, Any]] = {}
        for node in nodes:
            nics, networks = self._cabling(node, ifaces[node])
            for nic in nics.values():
                switches.setdefault(nic["switch"], {})
            hosts[node] = {
                "memory_gb": round(maxmem[node] / 2**30, 1),
                "votes": int(members.get(node, {}).get("quorum_votes", 1)),
                "nics": nics,
                "networks": networks,
            }

        storages = self._storages()
        ceph_network = self._ceph(nodes, hosts, ifaces, storages)
        self._local_pools(nodes, hosts, storages)
        cluster_networks = self._cluster_networks(nodes, members, status, ifaces, hosts)
        guests = self._guests(resources, storages)
        cluster = next((s["name"] for s in status if s.get("type") == "cluster"), "proxmox")
        doc: dict[str, Any] = {
            "name": cluster,
            "switches": switches,
            "hosts": hosts,
            "storages": {
                k: {a: b for a, b in v.items() if not a.startswith("_")}
                for k, v in storages.items()
            },
            "guests": guests,
        }
        if len(nodes) > 1 and cluster_networks:
            doc["cluster"] = {"networks": cluster_networks}
        if ceph_network:
            doc["ceph"] = {"network": ceph_network}
        self.notes.append(
            "power feeds, switch-to-switch links, NIC cards and the gateway are not visible "
            "to Proxmox: add them by hand"
        )
        return doc

    def _cabling(
        self, node: str, ifaces: list[dict[str, Any]]
    ) -> tuple[dict[str, dict[str, str]], dict[str, list[str]]]:
        """Resolve each bridge, bond and VLAN down to its physical NICs."""
        by_name = {i["iface"]: i for i in ifaces}
        seen = {n.interface: n for n in self.neighbours.get(node, [])}

        def physical(name: str, trail: frozenset[str] = frozenset()) -> list[str]:
            iface = by_name.get(name)
            if iface is None or name in trail:
                base = name.rpartition(".")[0]
                return physical(base, trail | {name}) if base and name not in trail else []
            if iface.get("type") == "eth":
                return [name]
            below = " ".join(
                str(iface.get(k) or "")
                for k in ("bridge_ports", "slaves", "ovs_ports", "ovs_bonds", "vlan-raw-device")
            ).split()
            if not below and "." in name:
                below = [name.rpartition(".")[0]]
            found: list[str] = []
            for part in below:
                found += [p for p in physical(part, trail | {name}) if p not in found]
            return found

        networks = {
            name: nics
            for name, iface in by_name.items()
            if (
                iface.get("address")
                or iface.get("cidr")
                or "bridge" in str(iface.get("type")).lower()
            )
            and (nics := physical(name))
        }
        used = sorted({nic for nics in networks.values() for nic in nics})
        cabled: dict[str, dict[str, str]] = {}
        for nic in used:
            hit = seen.get(nic)
            if hit:
                cabled[nic] = {"switch": hit.switch, "port": hit.port}
            else:
                cabled[nic] = {"switch": UNKNOWN_SWITCH}
                self.notes.append(f"{node}/{nic}: no LLDP neighbour, assumed on {UNKNOWN_SWITCH}")
        return cabled, networks

    def _storages(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for item in self.api.get("/storage"):
            name, kind = item["storage"], item["type"]
            if item.get("disable"):
                continue
            if kind in ("rbd", "cephfs") and not item.get("monhost"):
                out[name] = {"type": "ceph", "_pool": item.get("pool", "")}
            elif kind in _LOCAL_TYPES and not item.get("shared"):
                out[name] = {"type": "local"}
            else:
                self.notes.append(f"storage {name} ({kind}) is external: model it by hand")
        return out

    def _ceph(
        self,
        nodes: list[str],
        hosts: dict[str, dict[str, Any]],
        ifaces: dict[str, list[dict[str, Any]]],
        storages: dict[str, dict[str, Any]],
    ) -> str:
        pools = [s for s in storages.values() if s["type"] == "ceph"]
        if not pools:
            return ""
        first = nodes[0]
        details = {p.get("pool_name"): p for p in self._optional(f"/nodes/{first}/ceph/pool", [])}
        for sto in pools:
            info = details.get(sto["_pool"], {})
            sto["size"] = int(info.get("size", 3))
            sto["min_size"] = int(info.get("min_size", 2))
        mons = self._optional(f"/nodes/{first}/ceph/mon", [])
        address = ""
        for mon in mons:
            host = mon.get("host") or mon.get("name")
            if host in hosts:
                hosts[host]["mon"] = True
                address = address or str(mon.get("addr", ""))
        self._osds(self._optional(f"/nodes/{first}/ceph/osd", {}), hosts)
        ip = re.sub(r"[:/]\d+(?:/\d+)?$", "", address).strip("[]")
        for node in nodes:
            if name := self._iface_in_same_subnet(ifaces[node], ip):
                return name
        fallback = next((n for h in hosts.values() for n in h["networks"]), "")
        self.notes.append(f"could not match the Ceph network, assumed {fallback or 'none'}")
        return fallback

    def _osds(self, tree: Any, hosts: dict[str, dict[str, Any]]) -> None:
        stack = [tree.get("root", tree)] if isinstance(tree, dict) else []
        while stack:
            item = stack.pop()
            children = item.get("children") or []
            if item.get("type") == "host" and item.get("name") in hosts:
                hosts[item["name"]]["osds"] = {
                    str(c["id"]): f"osd-{c['id']}" for c in children if c.get("type") == "osd"
                }
            stack.extend(children)

    def _local_pools(
        self,
        nodes: list[str],
        hosts: dict[str, dict[str, Any]],
        storages: dict[str, dict[str, Any]],
    ) -> None:
        local = [s for s, v in storages.items() if v["type"] == "local"]
        for node in nodes:
            hosts[node]["pools"] = {s: {"layout": "single", "disks": [f"{s}-disk"]} for s in local}
        if local:
            self.notes.append(
                f"local storage ({', '.join(local)}) is assumed to be a single disk: "
                "set the real layout by hand"
            )

    def _iface_in_same_subnet(self, ifaces: list[dict[str, Any]], ip: str) -> str:
        try:
            wanted = ipaddress.ip_address(ip)
        except ValueError:
            return ""
        for iface in ifaces:
            for key in ("cidr", "cidr6"):
                try:
                    if wanted in ipaddress.ip_interface(iface.get(key) or "").network:
                        return str(iface["iface"])
                except ValueError:
                    continue
        return ""

    def _cluster_networks(
        self,
        nodes: list[str],
        members: dict[str, dict[str, Any]],
        status: list[dict[str, Any]],
        ifaces: dict[str, list[dict[str, Any]]],
        hosts: dict[str, dict[str, Any]],
    ) -> list[str]:
        ips = {s["name"]: s.get("ip", "") for s in status if s.get("type") == "node"}
        found: list[str] = []
        for node in nodes:
            member = members.get(node, {})
            rings = [str(v) for k, v in sorted(member.items()) if re.match(r"^ring\d+_addr$", k)]
            for address in rings or [ips.get(node, "")]:
                name = self._iface_in_same_subnet(ifaces[node], address)
                if name and name in hosts[node]["networks"] and name not in found:
                    found.append(name)
        if not found and len(nodes) > 1:
            self.notes.append("could not match corosync links to interfaces: set cluster.networks")
        return found

    def _guests(
        self, resources: list[dict[str, Any]], storages: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        ha = {
            str(r["sid"]).partition(":")[2]: r
            for r in self._optional("/cluster/ha/resources", [])
            if r.get("state", "started") in ("started", "enabled")
        }
        allowed = self._ha_limits(ha)
        guests: dict[str, dict[str, Any]] = {}
        for res in sorted(resources, key=lambda r: r.get("vmid", 0)):
            if res["type"] not in ("qemu", "lxc") or res.get("template"):
                continue
            if res.get("status") != "running":
                continue
            vmid = str(res["vmid"])
            config = self._optional(f"/nodes/{res['node']}/{res['type']}/{vmid}/config", {})
            used: list[str] = []
            nets: list[str] = []
            for key, value in config.items():
                text = str(value)
                if _DISK_KEY.match(key) and "media=cdrom" not in text:
                    name = text.partition(":")[0]
                    if name in storages and name not in used:
                        used.append(name)
                elif _NET_KEY.match(key):
                    bridge = re.search(r"(?:^|,)bridge=([^,]+)", text)
                    if bridge and bridge[1] not in nets:
                        nets.append(bridge[1])
            guest: dict[str, Any] = {
                "name": res.get("name", ""),
                "host": res["node"],
                "memory_gb": round(res.get("maxmem", 0) / 2**30, 1),
                "storages": used,
                "networks": nets,
            }
            if vmid in ha:
                guest["ha"] = True
                if allowed.get(vmid):
                    guest["ha_hosts"] = allowed[vmid]
            guests[vmid] = guest
        return guests

    def _ha_limits(self, ha: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
        """Hard placement limits, from HA rules (PVE 9) or HA groups (PVE 8)."""

        def names(text: Any) -> list[str]:
            return [part.partition(":")[0] for part in str(text or "").split(",") if part]

        limits: dict[str, list[str]] = {}
        if not ha:
            return limits
        if any(r.get("group") for r in ha.values()):
            groups = {g["group"]: g for g in self._optional("/cluster/ha/groups", [])}
            for vmid, res in ha.items():
                group = groups.get(res.get("group"), {})
                if group.get("restricted"):
                    limits[vmid] = names(group.get("nodes"))
            return limits
        for rule in self._optional("/cluster/ha/rules", []):
            if (
                rule.get("type") == "node-affinity"
                and rule.get("strict")
                and not rule.get("disable")
            ):
                for sid in str(rule.get("resources", "")).split(","):
                    limits[sid.partition(":")[2]] = names(rule.get("nodes"))
        return limits
