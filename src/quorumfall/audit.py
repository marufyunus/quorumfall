"""Find single points of failure, and compare two inventories."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations

from quorumfall.inventory import Inventory
from quorumfall.simulate import Result, State, simulate, targets

LEVELS = ("low", "medium", "high")


@dataclass(frozen=True)
class Finding:
    level: str
    targets: tuple[str, ...]
    summary: str
    down: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, ...]:
        return self.targets


def _judge(inv: Inventory, result: Result, already_down: set[str]) -> Finding | None:
    down = tuple(g for g in result.guests_in(State.DOWN) if g not in already_down)
    storages = [s for s, v in result.storages.items() if v.state is State.DOWN]
    parts: list[str] = []
    if result.quorum.state is State.DOWN:
        parts.append("cluster loses quorum")
    if storages:
        parts.append(f"storage down: {', '.join(storages)}")
    if down:
        parts.append(f"{len(down)} of {len(inv.guests)} guests down")
    if not parts:
        return None
    # An HA guest going down means the redundancy someone paid for did not work.
    ha_broken = any(inv.guests[g].ha for g in down)
    if result.quorum.state is State.DOWN or storages or ha_broken:
        level = "high"
    elif len(down) > 1:
        level = "medium"
    else:
        level = "low"
    return Finding(level, result.failed, ", ".join(parts), down)


def audit(inv: Inventory, *, pairs: bool = False) -> list[Finding]:
    """Fail every component on its own (and optionally every pair)."""
    baseline = set(simulate(inv).guests_in(State.DOWN))
    names = targets(inv)
    findings: list[Finding] = []
    single: dict[str, set[str]] = {}
    for target in names:
        result = simulate(inv, [target])
        finding = _judge(inv, result, baseline)
        single[target] = set(finding.down) if finding else set()
        if finding:
            findings.append(finding)
    if pairs:
        known = {f.targets[0] for f in findings}
        for a, b in combinations([n for n in names if n not in known], 2):
            finding = _judge(inv, simulate(inv, [a, b]), baseline)
            if finding:
                findings.append(finding)
    findings.sort(key=lambda f: (len(f.targets), -LEVELS.index(f.level), -len(f.down), f.targets))
    return findings


def regressions(before: Inventory, after: Inventory) -> list[Finding]:
    """Single points of failure that are new, or hit more guests, in ``after``."""
    old = {f.key: f for f in audit(before)}
    worse = []
    for finding in audit(after):
        previous = old.get(finding.key)
        if (
            previous is None
            or LEVELS.index(finding.level) > LEVELS.index(previous.level)
            or set(finding.down) - set(previous.down)
        ):
            worse.append(finding)
    return worse
