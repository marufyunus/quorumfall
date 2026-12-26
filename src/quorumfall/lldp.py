"""Read switch cabling from ``lldpcli show neighbors -f json0`` output."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Neighbour:
    interface: str
    switch: str
    port: str


def _values(node: Any, key: str) -> Iterator[Any]:
    """json0 wraps everything in lists; plain json does so only sometimes."""
    value = node.get(key) if isinstance(node, dict) else None
    if isinstance(value, list):
        yield from value
    elif value is not None:
        yield value


def _text(node: Any, key: str) -> str:
    for item in _values(node, key):
        found = item.get("value") if isinstance(item, dict) else item
        if found:
            return str(found)
    return ""


def parse(document: Any) -> list[Neighbour]:
    found: list[Neighbour] = []
    for root in _values(document, "lldp"):
        for iface in _values(root, "interface"):
            name = str(iface.get("name", "")) if isinstance(iface, dict) else ""
            chassis: Any = next(_values(iface, "chassis"), {})
            port: Any = next(_values(iface, "port"), {})
            switch = _text(chassis, "name") or _text(chassis, "id")
            if name and switch:
                found.append(Neighbour(name, switch, _text(port, "id") or _text(port, "descr")))
    return found


def read_dir(folder: Path) -> dict[str, list[Neighbour]]:
    """One ``<host>.json`` file per host."""
    return {
        file.stem: parse(json.loads(file.read_text(encoding="utf-8")))
        for file in sorted(folder.glob("*.json"))
    }
