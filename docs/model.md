# How the model decides

A simulation is only useful if you know what it assumes.

## Order of evaluation

1. **Power.** A component with feeds fails when every feed has failed. No feeds listed means
   power is not modelled for it.
2. **Network.** Surviving switches and links form layer-2 segments. A host reaches a segment
   through any working NIC in the named network.
3. **Quorum.** Hosts that share a segment on any cluster network form a partition. A partition
   needs more than half of all votes.
4. **Ceph.** Monitors need a majority in one segment. An OSD is up if its disk is up and its host
   reaches that segment.
5. **Guests.** Each guest is checked where it runs, then moved by HA if that applies.

## States

| State | Meaning |
|---|---|
| `ok` | Unaffected |
| `degraded` | Working, with less redundancy than before |
| `restarted` | Goes down, then HA starts it on another host |
| `down` | Stays down until someone acts |

## Rules worth knowing

- **HA only reacts to lost hosts.** If a host keeps quorum but loses its guest network or
  storage, HA does not move the guest. It is reported as `down`.
- **No quorum means HA guests stop.** Hosts running HA guests fence themselves. Guests without HA
  keep running.
- **Ceph is worst case.** If any OSD in a failure domain is lost, that domain counts as a lost
  replica, because some placement group may live there. With `size` 3 and `min_size` 2, two hit
  domains means blocked I/O. In practice only some placement groups may be affected.
- **Failover fills the emptiest host first**, starting with the largest guest. Memory is the only
  resource checked. A host with no `memory_gb` is treated as having no limit.

## Audit levels

| Level | When |
|---|---|
| `high` | Quorum, a whole storage, or an HA guest is lost |
| `medium` | More than one guest is lost, none of them HA |
| `low` | One guest without HA is lost |

## Not modelled

- Time: Ceph recovery, HA delays and live migration
- Performance and bandwidth under failure
- Spanning tree, routing, and LACP or MLAG misconfiguration
- QDevices, CRUSH rules beyond host and OSD, erasure-coded pools
- Guests that provide storage or networking to other guests
