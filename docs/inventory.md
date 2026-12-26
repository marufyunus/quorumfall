# Inventory reference

YAML or JSON. `quorumfall demo lab.yaml` writes a complete example, and
`quorumfall check -i lab.yaml` reports every mistake at once.

```yaml
name: lab
power: [feed-a, feed-b]

switches:
  leaf1: {power: [feed-a, feed-b]}
  leaf2: {power: [feed-a, feed-b]}
switch_links:
  - {a: leaf1, b: leaf2, name: peer-link}   # list parallel cables separately

devices:                                    # firewalls, routers, NAS
  fw1: {uplinks: [leaf1, leaf2], power: [feed-a]}
gateway: fw1                                # optional: guests must be able to reach it

cluster: {networks: [cluster, storage]}     # one per corosync link
ceph: {network: storage}

hosts:
  pve1:
    memory_gb: 256
    votes: 1
    mon: true                               # runs a Ceph monitor
    power: [feed-a, feed-b]
    nics:
      ens1f0: {switch: leaf1, port: xe-0/0/1, card: slot1}
    networks:                               # network name -> NICs that carry it
      cluster: [ens1f0]
    pools:
      local-zfs: {layout: mirror, disks: [sda, sdb]}
    osds: {0: nvme0n1}                      # OSD id -> disk

storages:
  ceph-vm: {type: ceph, size: 3, min_size: 2, failure_domain: host}
  local-zfs: {type: local}                  # matches a pool name on each host
  nas: {type: shared, server: nas1, network: storage}

guests:
  100:
    name: web-1
    host: pve1
    memory_gb: 32
    storages: [ceph-vm]
    networks: [vm]
    ha: true
    ha_hosts: [pve1, pve2]                  # optional hard limit
```

Pool layouts: `single`, `stripe`, `mirror`, `raidz1`, `raidz2`, `raidz3`.

## Failure targets

| Target | Example |
|---|---|
| Power feed | `power:feed-a` |
| Switch | `switch:leaf1` |
| Link between switches | `link:peer-link` |
| Device | `device:fw1` |
| Host | `host:pve1` |
| Dual-port card | `card:pve1/slot1` |
| NIC or its cable | `nic:pve1/ens1f0` |
| Disk | `disk:pve1/sda` |
