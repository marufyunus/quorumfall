# quorumfall

[![CI](https://github.com/marufyunus/quorumfall/actions/workflows/ci.yml/badge.svg)](https://github.com/marufyunus/quorumfall/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)

**What breaks if I pull this cable, switch, disk or host?**

quorumfall models a Proxmox VE cluster together with the switches, power feeds and
storage underneath it. Then it fails things on paper, so you find the weak spots before
they find you.

![Failing a leaf switch in the demo cluster](docs/fail.svg)

In this demo, two guests on `pve2` go down when `leaf1` fails. They have HA and a bond, but
both bond links land on the same switch. The host stays in the cluster, so HA never moves them.

## Try it

You need Python 3.10 or newer. No cluster is required, because a demo is built in.

```console
pip install git+https://github.com/marufyunus/quorumfall
quorumfall audit -i demo
```

![Single points of failure in the demo cluster](docs/audit.svg)

## What you can do

| Command | Purpose |
|---|---|
| `quorumfall fail -i lab.yaml switch:leaf1 host:pve2` | Fail one or more things together |
| `quorumfall audit -i lab.yaml` | Fail every component in turn and rank what hurts |
| `quorumfall audit -i lab.yaml --pairs` | Also find pairs that are only fatal together |
| `quorumfall diff old.yaml new.yaml --fail-on high` | Block a change that adds a single point of failure |
| `quorumfall discover https://pve1.example.com:8006` | Build an inventory from the Proxmox API |
| `quorumfall targets -i lab.yaml` | List everything that can be failed |

Add `--json` to `fail`, `audit` and `diff` for scripts.

## Use your own cluster

**1. Collect switch cabling.** On each host with `lldpd` installed:

```console
lldpcli show neighbors -f json0 > lldp/$(hostname).json
```

**2. Discover the rest.** Create an API token with the `PVEAuditor` role on `/`. Discovery
only sends GET requests.

```console
export QUORUMFALL_TOKEN='audit@pve!quorumfall=<secret>'
quorumfall discover https://pve1.example.com:8006 \
  --ca-file pve-root-ca.pem --lldp lldp/ -o lab.yaml
```

**3. Fill the gaps.** Proxmox cannot see power feeds, links between switches, dual-port NIC
cards, or your gateway. Discovery prints a note for everything it could not learn. See the
[inventory reference](docs/inventory.md).

**4. Gate changes in CI.** Keep the inventory in Git, then:

```yaml
- run: git show origin/main:lab.yaml > before.yaml
- run: quorumfall diff before.yaml lab.yaml --fail-on medium
```

## What it models

- Corosync quorum, network partitions and HA fencing
- HA placement limits, and whether the surviving hosts have enough memory
- Ceph monitors, failure domains, `size` and `min_size`
- ZFS-style local pools, from single disk to raidz3
- Bonds, dual-port cards, inter-switch links and redundant power feeds

Results are deterministic and use worst-case assumptions. The
[model notes](docs/model.md) list each one, along with what is left out.

## Status

This is an early release. The simulator is covered by tests. Discovery has been tested against
a simulated API, not yet against a wide range of live clusters, so check a generated inventory
before you rely on it. Reports from real clusters are very welcome.

## License

[Apache 2.0](LICENSE). Copyright 2026 Maruf Yunus.

Not affiliated with Proxmox Server Solutions GmbH or the Ceph project.
