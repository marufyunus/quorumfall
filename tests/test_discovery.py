"""Discovery against a fake API with the response shapes Proxmox VE documents."""

from __future__ import annotations

import pytest

from quorumfall.inventory import parse
from quorumfall.lldp import Neighbour
from quorumfall.lldp import parse as parse_lldp
from quorumfall.proxmox import Discovery, HttpApi, ProxmoxError
from quorumfall.simulate import State, simulate

GB = 2**30


def network(n: int) -> list[dict]:
    return [
        {"iface": "eno1", "type": "eth"},
        {"iface": "eno2", "type": "eth"},
        {"iface": "eno3", "type": "eth"},
        {"iface": "bond0", "type": "bond", "slaves": "eno1 eno2"},
        {"iface": "vmbr0", "type": "bridge", "bridge_ports": "bond0", "cidr": f"192.0.2.{n}/24"},
        {"iface": "vmbr1", "type": "bridge", "bridge_ports": "bond0.20"},
        {"iface": "eno3.50", "type": "vlan", "cidr": f"198.51.100.{n}/24"},
    ]


class FakeApi:
    def __init__(self) -> None:
        nodes = ("a", "b", "c")
        self.data = {
            "/cluster/resources": [
                *({"type": "node", "node": n, "maxmem": 64 * GB} for n in nodes),
                {"type": "qemu", "vmid": 100, "node": "a", "name": "web", "status": "running",
                 "maxmem": 8 * GB},
                {"type": "lxc", "vmid": 101, "node": "b", "name": "dns", "status": "running",
                 "maxmem": GB},
                {"type": "qemu", "vmid": 102, "node": "b", "status": "stopped"},
                {"type": "qemu", "vmid": 900, "node": "a", "template": 1},
                {"type": "storage", "storage": "rbd", "node": "a"},
            ],
            "/cluster/status": [
                {"type": "cluster", "name": "lab"},
                *(
                    {"type": "node", "name": n, "ip": f"192.0.2.{i}"}
                    for i, n in enumerate(nodes, 1)
                ),
            ],
            "/cluster/config/nodes": [
                {"name": n, "quorum_votes": "1", "ring0_addr": f"192.0.2.{i}",
                 "ring1_addr": f"198.51.100.{i}"}
                for i, n in enumerate(nodes, 1)
            ],
            "/storage": [
                {"storage": "rbd", "type": "rbd", "pool": "vms"},
                {"storage": "local-lvm", "type": "lvmthin"},
                {"storage": "nas", "type": "nfs"},
                {"storage": "old", "type": "dir", "disable": 1},
            ],
            "/nodes/a/ceph/pool": [{"pool_name": "vms", "size": 3, "min_size": 2}],
            "/nodes/a/ceph/mon": [
                {"name": n, "host": n, "addr": f"198.51.100.{i}:6789/0"}
                for i, n in enumerate(nodes, 1)
            ],
            "/nodes/a/ceph/osd": {"root": {"children": [{"type": "root", "children": [
                {"type": "host", "name": n, "children": [{"type": "osd", "id": i}]}
                for i, n in enumerate(nodes)
            ]}]}},
            "/nodes/a/qemu/100/config": {
                "scsi0": "rbd:vm-100-disk-0,size=32G", "ide2": "none,media=cdrom",
                "net0": "virtio=BC:24:11:00:00:01,bridge=vmbr1,tag=20", "scsihw": "virtio-scsi-pci",
            },
            "/nodes/b/lxc/101/config": {
                "rootfs": "local-lvm:vm-101-disk-0,size=8G", "net0": "name=eth0,bridge=vmbr0",
            },
            "/cluster/ha/resources": [{"sid": "vm:100", "state": "started"}],
            "/cluster/ha/rules": [
                {"type": "node-affinity", "resources": "vm:100", "nodes": "a:2,b", "strict": 1}
            ],
            **{f"/nodes/{n}/network": network(i) for i, n in enumerate(nodes, 1)},
        }  # fmt: skip

    def get(self, path: str):
        if path not in self.data:
            raise ProxmoxError(f"GET {path}: HTTP 501")
        return self.data[path]


CABLES = {
    n: [Neighbour("eno1", "leaf1", "xe-0/0/1"), Neighbour("eno2", "leaf2", "xe-0/0/1"),
        Neighbour("eno3", "leaf1", "xe-0/0/9")]
    for n in "abc"
}  # fmt: skip


def test_discovery_builds_a_valid_inventory():
    discovery = Discovery(FakeApi(), CABLES)
    inv = parse(discovery.run())
    assert inv.name == "lab"
    assert set(inv.guests) == {"100", "101"}  # stopped guests and templates are ignored
    assert inv.guests["100"].storages == ("rbd",)
    assert inv.guests["100"].ha_hosts == ("a", "b")
    assert inv.hosts["a"].networks["vmbr1"] == ("eno1", "eno2")  # bridge -> vlan -> bond -> nic
    assert inv.hosts["a"].networks["eno3.50"] == ("eno3",)
    assert inv.hosts["b"].osds == {"1": "osd-1"}
    assert inv.ceph_network == "eno3.50"
    assert set(inv.cluster_networks) == {"vmbr0", "eno3.50"}
    assert "old" not in inv.storages
    assert any("nas" in note for note in discovery.notes)


def test_discovered_cluster_can_be_simulated():
    inv = parse(Discovery(FakeApi(), CABLES).run())
    assert simulate(inv).guests["100"].state is State.OK
    assert simulate(inv, ["switch:leaf2"]).guests["100"].state is State.DEGRADED
    assert simulate(inv, ["switch:leaf1"]).guests["100"].state is State.DOWN  # Ceph is on leaf1


def test_missing_lldp_is_noted_not_hidden():
    discovery = Discovery(FakeApi())
    inv = parse(discovery.run())
    assert set(inv.switches) == {"unknown-switch"}
    assert any("no LLDP neighbour" in note for note in discovery.notes)


def test_ha_groups_on_older_versions():
    api = FakeApi()
    api.data["/cluster/ha/resources"] = [{"sid": "vm:100", "group": "front"}]
    api.data["/cluster/ha/groups"] = [{"group": "front", "nodes": "b:1,c", "restricted": 1}]
    assert parse(Discovery(api, CABLES).run()).guests["100"].ha_hosts == ("b", "c")


def test_token_is_never_sent_without_tls():
    with pytest.raises(ProxmoxError, match="https"):
        HttpApi("http://pve.example.com:8006", "secret")


def test_lldp_json0_and_plain_json():
    json0 = {"lldp": [{"interface": [{
        "name": "eno1",
        "chassis": [{"id": [{"type": "mac", "value": "00:00:5e:00:53:01"}],
                     "name": [{"value": "leaf1"}]}],
        "port": [{"id": [{"type": "ifname", "value": "xe-0/0/1"}]}],
    }]}]}  # fmt: skip
    plain = {"lldp": {"interface": {
        "name": "eno1", "chassis": {"name": "leaf1"},
        "port": {"id": {"type": "ifname", "value": "xe-0/0/1"}},
    }}}  # fmt: skip
    want = [Neighbour("eno1", "leaf1", "xe-0/0/1")]
    assert parse_lldp(json0) == want
    assert parse_lldp(plain) == want
    assert parse_lldp({}) == []
