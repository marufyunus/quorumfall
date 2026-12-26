"""Plain-text and JSON output. Colour is only used on a terminal."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from quorumfall.audit import Finding
from quorumfall.inventory import Inventory
from quorumfall.simulate import SEVERITY, Result, State, Verdict

_COLOUR = {
    "ok": "32", "degraded": "33", "restarted": "36", "down": "31",
    "high": "31", "medium": "33", "low": "36",
}  # fmt: skip


class Painter:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def tag(self, word: str, width: int = 0) -> str:
        text = word.upper().ljust(width)
        return f"\033[1;{_COLOUR[word]}m{text}\033[0m" if self.enabled else text

    def bold(self, text: str) -> str:
        return f"\033[1m{text}\033[0m" if self.enabled else text


def _verdict_json(verdict: Verdict) -> dict[str, Any]:
    out: dict[str, Any] = {"state": verdict.state.value, "reasons": list(verdict.reasons)}
    if verdict.host:
        out["host"] = verdict.host
    return out


def result_json(result: Result) -> dict[str, Any]:
    return {
        "failed": list(result.failed),
        "quorum": _verdict_json(result.quorum),
        "hosts": {k: _verdict_json(v) for k, v in result.hosts.items()},
        "storages": {k: _verdict_json(v) for k, v in result.storages.items()},
        "guests": {k: _verdict_json(v) for k, v in result.guests.items()},
    }


def finding_json(finding: Finding) -> dict[str, Any]:
    return {
        "level": finding.level,
        "targets": list(finding.targets),
        "summary": finding.summary,
        "guests_down": list(finding.down),
    }


def result_text(inv: Inventory, result: Result, paint: Painter) -> str:
    title = " + ".join(result.failed) or "nothing (baseline)"
    lines = [f"{paint.bold('Failing')} {title}", ""]

    def row(label: str, verdict: Verdict) -> None:
        why = verdict.reasons or ("",)
        lines.append(f"  {paint.tag(verdict.state.value, 10)} {label:<18} {why[0]}".rstrip())
        lines.extend(f"  {'':<10} {'':<18} {extra}" for extra in why[1:])

    def worst_first(items: Iterable[tuple[str, Verdict]]) -> list[tuple[str, Verdict]]:
        return sorted(items, key=lambda kv: -SEVERITY[kv[1].state])

    lines.append(paint.bold("Cluster"))
    row("quorum", result.quorum)
    for name, verdict in result.hosts.items():
        if verdict.state is not State.OK:
            row(name, verdict)
    if result.storages:
        lines += ["", paint.bold("Storage")]
        for name, verdict in worst_first(result.storages.items()):
            row(name, verdict)
    if result.guests:
        lines += ["", paint.bold("Guests")]
        for gid, verdict in worst_first(result.guests.items()):
            row(inv.guests[gid].label, verdict)
    counts = [f"{len(result.guests_in(s))} {s.value}" for s in (State.DOWN, State.RESTARTED,
              State.DEGRADED, State.OK)]  # fmt: skip
    lines += ["", f"{len(result.guests)} guests: {', '.join(counts)}"]
    return "\n".join(lines)


def findings_text(findings: list[Finding], paint: Painter, empty: str) -> str:
    if not findings:
        return empty
    width = max(len(" + ".join(f.targets)) for f in findings)
    return "\n".join(
        f"{paint.tag(f.level, 7)} {' + '.join(f.targets):<{width}}  {f.summary}" for f in findings
    )
