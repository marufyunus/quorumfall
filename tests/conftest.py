from __future__ import annotations

import copy
from importlib import resources
from typing import Any

import pytest
import yaml

DEMO = yaml.safe_load(resources.files("quorumfall").joinpath("demo.yaml").read_text())


@pytest.fixture
def demo() -> dict[str, Any]:
    """The bundled cluster as a plain document each test may edit."""
    return copy.deepcopy(DEMO)


@pytest.fixture
def fixed(demo: dict[str, Any]) -> dict[str, Any]:
    """The same cluster with its deliberate mistakes repaired."""
    demo["devices"]["nas1"] = {"uplinks": ["leaf1", "leaf2"], "power": ["feed-a", "feed-b"]}
    demo["cluster"]["networks"] = ["cluster", "storage"]
    demo["hosts"]["pve2"]["nics"]["ens1f1"]["switch"] = "leaf2"
    demo["hosts"]["pve2"]["networks"]["vm"] = ["ens1f0", "ens2f1"]
    demo["hosts"]["pve2"]["networks"]["storage"] = ["ens2f0", "ens1f1"]
    demo["hosts"]["pve3"]["pools"]["local-zfs"] = {"layout": "mirror", "disks": ["sda", "sdb"]}
    return demo
