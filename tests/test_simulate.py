from __future__ import annotations

import pytest

from quorumfall.inventory import parse
from quorumfall.simulate import State, UnknownTarget, simulate, targets


def test_baseline_is_healthy(demo):
    result = simulate(parse(demo))
    assert result.quorum.state is State.OK
    assert {v.state for v in result.guests.values()} == {State.OK}
    assert {v.state for v in result.storages.values()} == {State.OK}


def test_bond_on_one_switch_does_not_help(demo):
    result = simulate(parse(demo), ["switch:leaf1"])
    assert result.guests_in(State.DOWN) == ["101", "102"]
    assert result.guests["100"].state is State.DEGRADED


def test_ha_does_not_move_a_guest_for_a_dead_vm_network(demo):
    # The host is still in the cluster, so HA sees nothing wrong.
    result = simulate(parse(demo), ["card:pve2/slot1"])
    assert result.guests["101"].state is State.DOWN
    assert result.guests["101"].host == "pve2"


def test_host_loss_restarts_ha_guests_and_strands_the_rest(demo):
    result = simulate(parse(demo), ["host:pve3"])
    assert result.guests["103"].state is State.RESTARTED
    assert result.guests["104"].state is State.DOWN
    assert result.quorum.state is State.DEGRADED


def test_losing_corosync_everywhere_fences_ha_guests_only(demo):
    result = simulate(parse(demo), ["switch:mgmt1"])
    assert result.quorum.state is State.DOWN
    assert result.guests_in(State.DOWN) == ["100", "101", "102", "103"]
    assert result.guests["104"].state is State.OK


def test_second_corosync_link_keeps_quorum(demo):
    demo["cluster"]["networks"] = ["cluster", "storage"]
    assert simulate(parse(demo), ["switch:mgmt1"]).quorum.state is State.OK


def test_isolated_host_is_fenced_and_guests_move(demo):
    result = simulate(parse(demo), ["nic:pve1/eno1"])
    assert result.hosts["pve1"].state is State.DEGRADED
    assert result.guests["100"].state is State.RESTARTED
    assert result.guests["105"].state is State.OK  # not HA, so it keeps running


def test_failover_respects_memory(demo):
    for name in ("pve1", "pve3"):
        demo["hosts"][name]["memory_gb"] = 170
    result = simulate(parse(demo), ["host:pve2"])
    # 96 GB fits on pve1 (170 - 48). The 32 GB guest then no longer fits anywhere.
    assert result.guests["102"].host == "pve1"
    assert result.guests["101"].state is State.DOWN
    assert "memory" in result.guests["101"].reasons[-1]


def test_failover_respects_allowed_hosts(demo):
    demo["guests"][101]["ha_hosts"] = ["pve2", "pve3"]
    assert simulate(parse(demo), ["host:pve2"]).guests["101"].host == "pve3"
    demo["guests"][101]["ha_hosts"] = ["pve2"]
    assert simulate(parse(demo), ["host:pve2"]).guests["101"].state is State.DOWN


def test_ha_guest_on_local_storage_cannot_fail_over(demo):
    del demo["hosts"]["pve1"]["pools"]["local-zfs"]
    del demo["hosts"]["pve2"]["pools"]["local-zfs"]
    demo["guests"][104]["ha"] = True
    verdict = simulate(parse(demo), ["host:pve3"]).guests["104"]
    assert verdict.state is State.DOWN
    assert any("no pool named local-zfs" in r for r in verdict.reasons)


@pytest.mark.parametrize(
    ("failures", "state"),
    [
        (["disk:pve1/nvme0n1"], State.DEGRADED),
        (["disk:pve1/nvme0n1", "disk:pve1/nvme1n1"], State.DEGRADED),  # same failure domain
        (["disk:pve1/nvme0n1", "disk:pve2/nvme0n1"], State.DOWN),  # two domains, min_size 2
    ],
)
def test_ceph_counts_failure_domains(demo, failures, state):
    assert simulate(parse(demo), failures).storages["ceph-vm"].state is state


def test_ceph_needs_monitor_majority(demo):
    demo["hosts"]["pve2"]["mon"] = demo["hosts"]["pve3"]["mon"] = False
    verdict = simulate(parse(demo), ["host:pve1"]).storages["ceph-vm"]
    assert verdict.state is State.DOWN
    assert "monitors" in verdict.reasons[0]


def test_ceph_with_fewer_domains_than_replicas_is_flagged(demo):
    demo["storages"]["ceph-vm"].update(size=4, min_size=2)
    assert simulate(parse(demo)).storages["ceph-vm"].state is State.DEGRADED


@pytest.mark.parametrize(
    ("layout", "disks", "survives"),
    [("mirror", 2, 1), ("mirror", 3, 2), ("raidz1", 4, 1), ("raidz2", 6, 2), ("stripe", 2, 0)],
)
def test_local_pool_layouts(demo, layout, disks, survives):
    names = [f"d{i}" for i in range(disks)]
    demo["hosts"]["pve3"]["pools"]["local-zfs"] = {"layout": layout, "disks": names}
    inv = parse(demo)
    ok = simulate(inv, [f"disk:pve3/{d}" for d in names[:survives]])
    assert ok.guests["104"].state is not State.DOWN
    bad = simulate(inv, [f"disk:pve3/{d}" for d in names[: survives + 1]])
    assert bad.guests["104"].state is State.DOWN


def test_split_fabric_cuts_off_single_homed_devices(demo):
    demo["hosts"]["pve1"]["networks"]["storage"] = ["ens2f0"]  # leaf1 only, nas1 is on leaf2
    inv = parse(demo)
    assert simulate(inv).guests["105"].state is State.OK
    cut = simulate(inv, ["link:peer-link"]).guests["105"]
    assert cut.state is State.DOWN
    assert "pve1 cannot reach nas1" in cut.reasons


def test_parallel_links_are_independent(demo):
    demo["switch_links"] = [{"a": "leaf1", "b": "leaf2"}, {"a": "leaf1", "b": "leaf2"}]
    inv = parse(demo)
    assert {"link:leaf1--leaf2", "link:leaf1--leaf2#2"} <= set(targets(inv))


def test_dual_feeds_survive_one_and_not_both(demo):
    inv = parse(demo)
    assert simulate(inv, ["power:feed-b"]).hosts["pve1"].state is not State.DOWN
    both = simulate(inv, ["power:feed-a", "power:feed-b"])
    assert len(both.guests_in(State.DOWN)) == len(inv.guests)


def test_single_node_needs_no_quorum(demo):
    raw = {"hosts": {"solo": {}}, "guests": {1: {"host": "solo", "ha": True}}}
    result = simulate(parse(raw))
    assert result.quorum.state is State.OK
    assert result.guests["1"].state is State.OK


def test_every_target_can_be_simulated(demo):
    inv = parse(demo)
    names = targets(inv)
    assert len(names) == len(set(names))
    for name in names:
        simulate(inv, [name])


def test_more_failures_never_bring_a_guest_back(fixed):
    inv = parse(fixed)
    names = targets(inv)
    for a in names[::3]:
        lost = set(simulate(inv, [a]).guests_in(State.DOWN))
        for b in names[::5]:
            storage = simulate(inv, [a, b])
            # HA can move a guest off a bad host, so only non-HA guests are monotonic.
            now = set(storage.guests_in(State.DOWN))
            assert {g for g in lost if not inv.guests[g].ha} <= now


def test_unknown_target_suggests_alternatives(demo):
    with pytest.raises(UnknownTarget, match="switch:leaf1"):
        simulate(parse(demo), ["switch:nope"])
