"""The failure simulator.

Evaluation runs bottom-up and is fully deterministic:

1. power, then switches, hosts, devices, NICs and disks
2. layer-2 connectivity, as connected components over the surviving switches
3. cluster quorum and Ceph (monitors, OSDs, pools)
4. guests, including HA restarts and whether they fit in memory

See docs/model.md for the assumptions behind each step.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum

from quorumfall.inventory import Guest, Host, Inventory, Storage


class State(str, Enum):
    OK = "ok"
    DEGRADED = "degraded"  # still serving, with less redundancy
    RESTARTED = "restarted"  # HA brings it back on another host
    DOWN = "down"


SEVERITY = {State.OK: 0, State.DEGRADED: 1, State.RESTARTED: 2, State.DOWN: 3}


@dataclass(frozen=True)
class Verdict:
    state: State
    reasons: tuple[str, ...] = ()
    host: str = ""


@dataclass(frozen=True)
class Result:
    failed: tuple[str, ...]
    quorum: Verdict
    storages: dict[str, Verdict]
    guests: dict[str, Verdict]
    hosts: dict[str, Verdict]

    def guests_in(self, state: State) -> list[str]:
        return [gid for gid, verdict in self.guests.items() if verdict.state is state]


class UnknownTarget(ValueError):
    pass


def targets(inv: Inventory) -> list[str]:
    """Every component that can be failed, in a stable order."""
    out = [f"power:{p}" for p in inv.power]
    out += [f"switch:{s}" for s in inv.switches]
    out += [f"link:{link.name}" for link in inv.switch_links]
    out += [f"device:{d}" for d in inv.devices]
    for host in inv.hosts.values():
        out.append(f"host:{host.name}")
        out += [
            f"card:{host.name}/{c}" for c in sorted({n.card for n in host.nics.values()} - {""})
        ]
        out += [f"nic:{host.name}/{n}" for n in host.nics]
        out += [f"disk:{host.name}/{d}" for d in sorted(host.disks)]
    return out


def check_targets(inv: Inventory, wanted: Iterable[str]) -> tuple[str, ...]:
    known = set(targets(inv))
    result = tuple(dict.fromkeys(wanted))
    for target in result:
        if target not in known:
            kind = target.partition(":")[0]
            similar = [t for t in sorted(known) if t.startswith(f"{kind}:")][:6]
            hint = f" (try {', '.join(similar)})" if similar else ""
            raise UnknownTarget(f"unknown target '{target}'{hint}")
    return result


@dataclass
class _World:
    """Which physical things survive a given set of failures."""

    inv: Inventory
    failed: frozenset[str]
    switches: set[str] = field(default_factory=set)
    hosts: set[str] = field(default_factory=set)
    devices: set[str] = field(default_factory=set)
    segment: dict[str, int] = field(default_factory=dict)  # switch -> component number

    def __post_init__(self) -> None:
        inv = self.inv
        self.switches = {
            s.name for s in inv.switches.values() if self._alive(f"switch:{s.name}", s.power)
        }
        self.hosts = {h.name for h in inv.hosts.values() if self._alive(f"host:{h.name}", h.power)}
        self.devices = {
            d.name for d in inv.devices.values() if self._alive(f"device:{d.name}", d.power)
        }
        self._segment_switches()

    def _alive(self, target: str, feeds: tuple[str, ...]) -> bool:
        if target in self.failed:
            return False
        return not feeds or any(f"power:{feed}" not in self.failed for feed in feeds)

    def _segment_switches(self) -> None:
        neighbours: dict[str, set[str]] = {s: set() for s in self.switches}
        for link in self.inv.switch_links:
            if f"link:{link.name}" in self.failed:
                continue
            if link.a in self.switches and link.b in self.switches:
                neighbours[link.a].add(link.b)
                neighbours[link.b].add(link.a)
        for number, start in enumerate(sorted(self.switches)):
            if start in self.segment:
                continue
            stack = [start]
            while stack:
                here = stack.pop()
                if here not in self.segment:
                    self.segment[here] = number
                    stack.extend(neighbours[here])

    def nic_up(self, host: Host, name: str) -> bool:
        nic = host.nics[name]
        return (
            host.name in self.hosts
            and nic.switch in self.switches
            and f"nic:{host.name}/{name}" not in self.failed
            and not (nic.card and f"card:{host.name}/{nic.card}" in self.failed)
        )

    def host_segments(self, host: Host, network: str) -> set[int]:
        """Layer-2 segments this host can reach over the given network."""
        return {
            self.segment[host.nics[n].switch]
            for n in host.networks.get(network, ())
            if self.nic_up(host, n)
        }

    def links_lost(self, host: Host, network: str) -> list[str]:
        return [n for n in host.networks.get(network, ()) if not self.nic_up(host, n)]

    def device_segments(self, name: str) -> set[int]:
        if name not in self.devices:
            return set()
        return {self.segment[s] for s in self.inv.devices[name].uplinks if s in self.switches}

    def disk_up(self, host: Host, disk: str) -> bool:
        return host.name in self.hosts and f"disk:{host.name}/{disk}" not in self.failed


def _groups(world: _World, networks: tuple[str, ...]) -> list[set[str]]:
    """Sets of live hosts that can talk to each other over any of the networks."""
    group_of: dict[str, set[str]] = {h: {h} for h in sorted(world.hosts)}
    for network in networks:
        by_segment: dict[int, str] = {}
        for name in sorted(world.hosts):
            for seg in sorted(world.host_segments(world.inv.hosts[name], network)):
                first = by_segment.setdefault(seg, name)
                if group_of[first] is not group_of[name]:
                    merged = group_of[first] | group_of[name]
                    for member in merged:
                        group_of[member] = merged
    unique: list[set[str]] = []
    for group in group_of.values():
        if not any(group is seen for seen in unique):
            unique.append(group)
    return unique


def _quorum(world: _World) -> tuple[Verdict, set[str]]:
    """Return the cluster verdict and the hosts inside the quorate partition."""
    inv = world.inv
    if len(inv.hosts) == 1:
        alive = set(world.hosts)
        return Verdict(State.OK if alive else State.DOWN), alive
    nets = inv.cluster_networks
    groups = _groups(world, nets) if nets else [set(world.hosts)]
    expected = sum(h.votes for h in inv.hosts.values())
    needed = expected // 2 + 1
    for group in groups:
        have = sum(inv.hosts[h].votes for h in group)
        if have >= needed:
            if have == expected:
                return Verdict(State.OK), group
            spare = have - needed
            return (
                Verdict(
                    State.DEGRADED,
                    (f"{have} of {expected} votes, {needed} needed, {spare} to spare",),
                ),
                group,
            )
    best = max((sum(inv.hosts[h].votes for h in g) for g in groups), default=0)
    return (
        Verdict(
            State.DOWN, (f"largest partition has {best} of {expected} votes, {needed} needed",)
        ),
        set(),
    )


@dataclass(frozen=True)
class _Ceph:
    mon_ok: bool
    segments: frozenset[int]
    osds_up: frozenset[str]
    reason: str = ""


def _ceph(world: _World) -> _Ceph:
    inv = world.inv
    net = inv.ceph_network
    mons = [h for h in inv.hosts.values() if h.mon]
    needed = len(mons) // 2 + 1
    votes: dict[int, int] = {}
    for host in mons:
        for seg in world.host_segments(host, net):
            votes[seg] = votes.get(seg, 0) + 1
    good = frozenset(seg for seg, count in votes.items() if count >= needed)
    if not good:
        best = max(votes.values(), default=0)
        return _Ceph(
            False,
            good,
            frozenset(),
            f"Ceph monitors lost quorum ({best} of {len(mons)} connected, {needed} needed)",
        )
    osds = frozenset(
        osd
        for host in inv.hosts.values()
        if world.host_segments(host, net) & good
        for osd, disk in host.osds.items()
        if world.disk_up(host, disk)
    )
    return _Ceph(True, good, osds)


def _ceph_pool(inv: Inventory, sto: Storage, ceph: _Ceph) -> Verdict:
    if not ceph.mon_ok:
        return Verdict(State.DOWN, (ceph.reason,))
    if sto.failure_domain == "host":
        domains = [set(h.osds) for h in inv.hosts.values() if h.osds]
    else:
        domains = [{osd} for h in inv.hosts.values() for osd in h.osds]
    # A placement group may use any OSD in a domain, so a partly failed domain
    # counts as a possible lost replica. This is the worst case on purpose.
    hit = sum(1 for d in domains if not d <= ceph.osds_up)
    if len(domains) < sto.size:
        return Verdict(
            State.DOWN if len(domains) - hit < sto.min_size else State.DEGRADED,
            (f"only {len(domains)} {sto.failure_domain}s for {sto.size} replicas",),
        )
    if hit == 0:
        return Verdict(State.OK)
    left = max(sto.size - hit, 0)
    detail = (
        f"{hit} {sto.failure_domain}(s) lost OSDs, worst case {left} of {sto.size} replicas left"
    )
    if left < sto.min_size:
        return Verdict(State.DOWN, (f"{detail}, min_size is {sto.min_size}",))
    return Verdict(State.DEGRADED, (detail,))


def _storage_on(
    world: _World, sto: Storage, host: Host, ceph: _Ceph, pool: dict[str, Verdict]
) -> Verdict:
    """Can this host use this storage right now?"""
    if sto.type == "local":
        disks = host.pools.get(sto.name)
        if disks is None:
            return Verdict(State.DOWN, (f"{host.name} has no pool named {sto.name}",))
        lost = [d for d in disks.disks if not world.disk_up(host, d)]
        if len(lost) > disks.tolerates:
            return Verdict(State.DOWN, (f"{sto.name} on {host.name} lost {', '.join(lost)}",))
        if lost:
            return Verdict(
                State.DEGRADED, (f"{sto.name} on {host.name} is missing {', '.join(lost)}",)
            )
        return Verdict(State.OK)
    if sto.type == "ceph":
        if pool[sto.name].state is State.DOWN:
            return Verdict(State.DOWN, (f"storage {sto.name} is down",))
        if not world.host_segments(host, world.inv.ceph_network) & ceph.segments:
            return Verdict(State.DOWN, (f"{host.name} cannot reach Ceph",))
        if pool[sto.name].state is State.DEGRADED:
            return Verdict(State.DEGRADED, (f"storage {sto.name} is degraded",))
        return Verdict(State.OK)
    if sto.server not in world.devices:
        return Verdict(State.DOWN, (f"storage server {sto.server} is down",))
    if not world.host_segments(host, sto.network) & world.device_segments(sto.server):
        return Verdict(State.DOWN, (f"{host.name} cannot reach {sto.server}",))
    return Verdict(State.OK)


def _placed(
    world: _World, guest: Guest, host: Host, ceph: _Ceph, pool: dict[str, Verdict]
) -> Verdict:
    """State of a guest if it runs on this (live) host."""
    down: list[str] = []
    weak: list[str] = []
    for name in guest.storages:
        verdict = _storage_on(world, world.inv.storages[name], host, ceph, pool)
        if verdict.state is State.DOWN:
            down.extend(verdict.reasons)
        elif verdict.state is State.DEGRADED:
            weak.extend(verdict.reasons)
    for net in guest.networks:
        if net not in host.networks:
            down.append(f"{host.name} has no network {net}")
            continue
        segments = world.host_segments(host, net)
        if not segments:
            down.append(f"network {net} on {host.name} has no working link")
        elif world.inv.gateway and not segments & world.device_segments(world.inv.gateway):
            down.append(f"network {net} on {host.name} cannot reach {world.inv.gateway}")
        elif lost := world.links_lost(host, net):
            weak.append(f"network {net} on {host.name} lost {', '.join(lost)}")
    if down:
        return Verdict(State.DOWN, tuple(dict.fromkeys(down)), host.name)
    if weak:
        return Verdict(State.DEGRADED, tuple(dict.fromkeys(weak)), host.name)
    return Verdict(State.OK, (), host.name)


def _guests(
    world: _World, quorate: set[str], ceph: _Ceph, pool: dict[str, Verdict]
) -> dict[str, Verdict]:
    inv = world.inv
    free = {h: inv.hosts[h].memory_gb for h in world.hosts}
    verdicts: dict[str, Verdict] = {}
    moving: list[Guest] = []
    for guest in inv.guests.values():
        if guest.ha and guest.host not in quorate:
            # HA hosts outside the quorate partition fence themselves, so their
            # HA guests stop there even if the host itself still has power.
            moving.append(guest)
        elif guest.host not in world.hosts:
            verdicts[guest.id] = Verdict(State.DOWN, (f"host {guest.host} is down",))
        else:
            free[guest.host] -= guest.memory_gb
            verdicts[guest.id] = _placed(world, guest, inv.hosts[guest.host], ceph, pool)

    # Largest first, onto the host with the most room.
    for guest in sorted(moving, key=lambda g: (-g.memory_gb, g.id)):
        verdicts[guest.id] = _failover(world, guest, quorate, free, ceph, pool)
    return {gid: verdicts[gid] for gid in inv.guests}


def _failover(
    world: _World,
    guest: Guest,
    quorate: set[str],
    free: dict[str, float],
    ceph: _Ceph,
    pool: dict[str, Verdict],
) -> Verdict:
    inv = world.inv
    left = "is down" if guest.host not in world.hosts else "left the quorate partition"
    first = f"host {guest.host} {left}"
    if not quorate:
        return Verdict(State.DOWN, (first, "no quorum, so HA cannot restart it"))
    allowed = guest.ha_hosts or tuple(inv.hosts)
    candidates = [h for h in allowed if h in quorate and h != guest.host]
    if not candidates:
        return Verdict(State.DOWN, (first, "no allowed HA host is available"))
    usable: list[str] = []
    blockers: list[str] = []
    for name in candidates:
        verdict = _placed(world, guest, inv.hosts[name], ceph, pool)
        if verdict.state is State.DOWN:
            blockers.extend(verdict.reasons)
        else:
            usable.append(name)
    if not usable:
        return Verdict(State.DOWN, (first, *dict.fromkeys(blockers)))
    # A host with no stated memory is treated as having no known limit.
    room = [h for h in usable if not inv.hosts[h].memory_gb or free[h] >= guest.memory_gb]
    if not room:
        return Verdict(State.DOWN, (first, f"no HA host has {guest.memory_gb:g} GB of memory free"))
    target = max(room, key=lambda h: (free[h], h))
    free[target] -= guest.memory_gb
    return Verdict(State.RESTARTED, (first, f"HA restarts it on {target}"), target)


def simulate(inv: Inventory, failures: Iterable[str] = ()) -> Result:
    """Fail the given targets together and report what is left."""
    failed = check_targets(inv, failures)
    world = _World(inv, frozenset(failed))
    quorum, quorate = _quorum(world)
    uses_ceph = any(s.type == "ceph" for s in inv.storages.values())
    ceph = _ceph(world) if uses_ceph else _Ceph(True, frozenset(), frozenset())

    pool: dict[str, Verdict] = {}
    for sto in inv.storages.values():
        if sto.type == "ceph":
            pool[sto.name] = _ceph_pool(inv, sto, ceph)
        elif sto.type == "shared":
            if world.device_segments(sto.server):
                pool[sto.name] = Verdict(State.OK)
            else:
                pool[sto.name] = Verdict(State.DOWN, (f"{sto.server} is down or unreachable",))
        else:
            each = [
                _storage_on(world, sto, h, ceph, pool)
                for h in inv.hosts.values()
                if sto.name in h.pools
            ]
            worst = max((v.state for v in each), key=SEVERITY.__getitem__, default=State.OK)
            why = tuple(r for v in each for r in v.reasons)
            # Local storage is per host, so losing one copy is not a full outage.
            if worst is State.DOWN and any(v.state is not State.DOWN for v in each):
                worst = State.DEGRADED
            pool[sto.name] = Verdict(worst, why)

    hosts = {}
    for name in inv.hosts:
        if name not in world.hosts:
            hosts[name] = Verdict(State.DOWN, ("failed or without power",))
        elif quorate and name not in quorate:
            hosts[name] = Verdict(State.DEGRADED, ("outside the quorate partition",))
        else:
            hosts[name] = Verdict(State.OK)
    return Result(failed, quorum, pool, _guests(world, quorate, ceph, pool), hosts)
