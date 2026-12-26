"""Typed inventory: what exists, and how it is wired together.

The inventory is a plain YAML or JSON document. Loading it validates every
cross-reference, so the simulator never has to guess about a dangling name.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

STORAGE_TYPES = ("ceph", "local", "shared")
LAYOUTS = ("single", "stripe", "mirror", "raidz1", "raidz2", "raidz3")


class InventoryError(ValueError):
    """The inventory is malformed. Carries every problem found, not just the first."""

    def __init__(self, problems: Iterable[str]) -> None:
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class Nic:
    name: str
    switch: str
    port: str = ""
    card: str = ""


@dataclass(frozen=True)
class DiskPool:
    """A host-local pool of disks, such as a ZFS mirror."""

    name: str
    layout: str
    disks: tuple[str, ...]

    @property
    def tolerates(self) -> int:
        """How many disks can fail before the pool is lost."""
        return {
            "single": 0,
            "stripe": 0,
            "mirror": len(self.disks) - 1,
            "raidz1": 1,
            "raidz2": 2,
            "raidz3": 3,
        }[self.layout]


@dataclass(frozen=True)
class Host:
    name: str
    memory_gb: float = 0.0
    votes: int = 1
    power: tuple[str, ...] = ()
    nics: Mapping[str, Nic] = field(default_factory=dict)
    networks: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    pools: Mapping[str, DiskPool] = field(default_factory=dict)
    osds: Mapping[str, str] = field(default_factory=dict)  # osd id -> disk name
    mon: bool = False

    @property
    def disks(self) -> set[str]:
        found = set(self.osds.values())
        for pool in self.pools.values():
            found.update(pool.disks)
        return found


@dataclass(frozen=True)
class Switch:
    name: str
    power: tuple[str, ...] = ()


@dataclass(frozen=True)
class SwitchLink:
    """One cable between two switches. Parallel cables are separate links."""

    name: str
    a: str
    b: str


@dataclass(frozen=True)
class Device:
    """Anything else on the network: a firewall, a NAS, a router."""

    name: str
    uplinks: tuple[str, ...] = ()
    power: tuple[str, ...] = ()


@dataclass(frozen=True)
class Storage:
    name: str
    type: str
    size: int = 3
    min_size: int = 2
    failure_domain: str = "host"
    server: str = ""
    network: str = ""


@dataclass(frozen=True)
class Guest:
    id: str
    name: str
    host: str
    memory_gb: float = 0.0
    storages: tuple[str, ...] = ()
    networks: tuple[str, ...] = ()
    ha: bool = False
    ha_hosts: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return f"{self.id} ({self.name})" if self.name else self.id


@dataclass(frozen=True)
class Inventory:
    name: str
    hosts: Mapping[str, Host]
    switches: Mapping[str, Switch] = field(default_factory=dict)
    switch_links: tuple[SwitchLink, ...] = ()
    devices: Mapping[str, Device] = field(default_factory=dict)
    power: tuple[str, ...] = ()
    storages: Mapping[str, Storage] = field(default_factory=dict)
    guests: Mapping[str, Guest] = field(default_factory=dict)
    cluster_networks: tuple[str, ...] = ()
    ceph_network: str = ""
    gateway: str = ""


def _names(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, int)):
        return (str(value),)
    return tuple(str(item) for item in value)


def _section(raw: Mapping[str, Any], key: str) -> dict[str, dict[str, Any]]:
    value = raw.get(key) or {}
    if not isinstance(value, Mapping):
        raise InventoryError([f"'{key}' must be a mapping of name to settings"])
    out: dict[str, dict[str, Any]] = {}
    for name, body in value.items():
        if body is not None and not isinstance(body, Mapping):
            raise InventoryError([f"'{key}.{name}' must be a mapping"])
        out[str(name)] = dict(body or {})
    return out


def _host(name: str, body: Mapping[str, Any]) -> Host:
    nics = {
        nic: Nic(nic, str(v.get("switch", "")), str(v.get("port", "")), str(v.get("card", "")))
        for nic, v in _section(body, "nics").items()
    }
    pools = {
        pool: DiskPool(pool, str(v.get("layout", "single")), _names(v.get("disks")))
        for pool, v in _section(body, "pools").items()
    }
    return Host(
        name=name,
        memory_gb=float(body.get("memory_gb", 0)),
        votes=int(body.get("votes", 1)),
        power=_names(body.get("power")),
        nics=nics,
        networks={str(k): _names(v) for k, v in (body.get("networks") or {}).items()},
        pools=pools,
        osds={str(k): str(v) for k, v in (body.get("osds") or {}).items()},
        mon=bool(body.get("mon", False)),
    )


def _links(raw: Any) -> tuple[SwitchLink, ...]:
    links: list[SwitchLink] = []
    seen: dict[str, int] = {}
    for item in raw or []:
        a, b = str(item["a"]), str(item["b"])
        base = f"{a}--{b}"
        seen[base] = seen.get(base, 0) + 1
        fallback = base if seen[base] == 1 else f"{base}#{seen[base]}"
        links.append(SwitchLink(str(item.get("name", fallback)), a, b))
    return tuple(links)


def parse(raw: Any) -> Inventory:
    """Turn a decoded document into a validated :class:`Inventory`."""
    if not isinstance(raw, Mapping):
        raise InventoryError(["the inventory must be a mapping at the top level"])
    try:
        inv = _build(raw)
    except InventoryError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise InventoryError([f"malformed inventory: {type(exc).__name__}: {exc}"]) from exc
    problems = _problems(inv)
    if problems:
        raise InventoryError(problems)
    return inv


def _build(raw: Mapping[str, Any]) -> Inventory:
    cluster = raw.get("cluster") or {}
    ceph = raw.get("ceph") or {}
    return Inventory(
        name=str(raw.get("name", "inventory")),
        hosts={n: _host(n, b) for n, b in _section(raw, "hosts").items()},
        switches={
            n: Switch(n, _names(b.get("power"))) for n, b in _section(raw, "switches").items()
        },
        switch_links=_links(raw.get("switch_links")),
        devices={
            n: Device(n, _names(b.get("uplinks")), _names(b.get("power")))
            for n, b in _section(raw, "devices").items()
        },
        power=_names(raw.get("power")),
        storages={
            n: Storage(
                name=n,
                type=str(b.get("type", "")),
                size=int(b.get("size", 3)),
                min_size=int(b.get("min_size", 2)),
                failure_domain=str(b.get("failure_domain", "host")),
                server=str(b.get("server", "")),
                network=str(b.get("network", "")),
            )
            for n, b in _section(raw, "storages").items()
        },
        guests={
            n: Guest(
                id=n,
                name=str(b.get("name", "")),
                host=str(b.get("host", "")),
                memory_gb=float(b.get("memory_gb", 0)),
                storages=_names(b.get("storages")),
                networks=_names(b.get("networks")),
                ha=bool(b.get("ha", False)),
                ha_hosts=_names(b.get("ha_hosts")),
            )
            for n, b in _section(raw, "guests").items()
        },
        cluster_networks=_names(cluster.get("networks")),
        ceph_network=str(ceph.get("network", "")),
        gateway=str(raw.get("gateway") or ""),
    )


def _problems(inv: Inventory) -> list[str]:
    bad: list[str] = []

    def check(where: str, refs: Iterable[str], known: Iterable[str], what: str) -> None:
        pool = set(known)
        bad.extend(f"{where}: unknown {what} '{ref}'" for ref in refs if ref not in pool)

    if not inv.hosts:
        bad.append("no hosts are defined")
    for sw in inv.switches.values():
        check(f"switch {sw.name}", sw.power, inv.power, "power feed")
    for link in inv.switch_links:
        check(f"switch link {link.name}", (link.a, link.b), inv.switches, "switch")
    if len({link.name for link in inv.switch_links}) != len(inv.switch_links):
        bad.append("switch links must have unique names")
    for dev in inv.devices.values():
        check(f"device {dev.name}", dev.power, inv.power, "power feed")
        check(f"device {dev.name}", dev.uplinks, inv.switches, "switch")
    if inv.gateway:
        check("gateway", [inv.gateway], inv.devices, "device")

    owner: dict[str, str] = {}
    for host in inv.hosts.values():
        where = f"host {host.name}"
        check(where, host.power, inv.power, "power feed")
        for nic in host.nics.values():
            check(f"{where} nic {nic.name}", [nic.switch], inv.switches, "switch")
        for net, members in host.networks.items():
            check(f"{where} network {net}", members, host.nics, "nic")
        for pool in host.pools.values():
            if pool.layout not in LAYOUTS:
                bad.append(f"{where} pool {pool.name}: layout must be one of {', '.join(LAYOUTS)}")
            elif len(pool.disks) <= max(pool.tolerates, 0) or not pool.disks:
                bad.append(f"{where} pool {pool.name}: too few disks for {pool.layout}")
        for osd in host.osds:
            if osd in owner:
                bad.append(f"{where}: osd {osd} is already on host {owner[osd]}")
            owner[osd] = host.name

    all_networks = {net for host in inv.hosts.values() for net in host.networks}
    check("cluster", inv.cluster_networks, all_networks, "network")
    if inv.ceph_network:
        check("ceph", [inv.ceph_network], all_networks, "network")
    for sto in inv.storages.values():
        where = f"storage {sto.name}"
        if sto.type not in STORAGE_TYPES:
            bad.append(f"{where}: type must be one of {', '.join(STORAGE_TYPES)}")
        if sto.type == "shared":
            check(where, [sto.server], inv.devices, "device")
            check(where, [sto.network], all_networks, "network")
        if sto.type == "ceph":
            if sto.failure_domain not in ("host", "osd"):
                bad.append(f"{where}: failure_domain must be host or osd")
            if not 1 <= sto.min_size <= sto.size:
                bad.append(f"{where}: min_size must be between 1 and size")
            if not inv.ceph_network:
                bad.append(f"{where}: ceph.network is required when a ceph storage exists")
    for guest in inv.guests.values():
        where = f"guest {guest.id}"
        check(where, [guest.host], inv.hosts, "host")
        check(where, guest.storages, inv.storages, "storage")
        check(where, guest.networks, all_networks, "network")
        check(where, guest.ha_hosts, inv.hosts, "host")
    return bad


def load(path: str | Path) -> Inventory:
    """Read an inventory file. JSON is accepted because it is a subset of YAML."""
    file = Path(path)
    try:
        text = file.read_text(encoding="utf-8")
    except OSError as exc:
        raise InventoryError([f"cannot read {file}: {exc.strerror}"]) from exc
    try:
        raw = json.loads(text) if file.suffix == ".json" else yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        raise InventoryError([f"cannot parse {file}: {exc}"]) from exc
    return parse(raw)
