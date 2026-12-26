from __future__ import annotations

import json

import pytest
import yaml

from conftest import DEMO
from quorumfall.audit import audit, regressions
from quorumfall.cli import main
from quorumfall.inventory import InventoryError, load, parse


def test_all_problems_are_reported_at_once(demo):
    demo["hosts"]["pve1"]["nics"]["eno1"]["switch"] = "ghost"
    demo["guests"][100]["storages"] = ["missing"]
    demo["storages"]["ceph-vm"]["min_size"] = 9
    with pytest.raises(InventoryError) as err:
        parse(demo)
    text = str(err.value)
    assert "ghost" in text and "missing" in text and "min_size" in text


@pytest.mark.parametrize(
    "raw",
    [[], {"hosts": []}, {"hosts": {"a": 3}}, {}, {"hosts": {"a": {"memory_gb": "lots"}}},
     {"hosts": {"a": {}}, "switch_links": [{"a": "x"}]}],
)  # fmt: skip
def test_malformed_documents_raise_cleanly(raw):
    with pytest.raises(InventoryError):
        parse(raw)


def test_osd_ids_are_unique_across_hosts(demo):
    demo["hosts"]["pve2"]["osds"] = {0: "nvme0n1"}
    with pytest.raises(InventoryError, match="osd 0 is already on host pve1"):
        parse(demo)


def test_json_and_yaml_load_the_same(tmp_path, demo):
    (tmp_path / "a.json").write_text(json.dumps(demo))
    (tmp_path / "a.yaml").write_text(yaml.safe_dump(demo))
    assert load(tmp_path / "a.json") == load(tmp_path / "a.yaml")


def test_audit_finds_the_planted_mistakes(demo):
    found = {f.targets[0]: f for f in audit(parse(demo))}
    assert found["switch:mgmt1"].level == "high"
    assert found["switch:leaf1"].down == ("101", "102")
    assert "nas-iso" in found["device:nas1"].summary
    assert "disk:pve3/sda" in found


def test_audit_is_quiet_about_the_repaired_parts(fixed):
    found = {f.targets[0] for f in audit(parse(fixed))}
    assert not found & {"switch:mgmt1", "switch:leaf1", "switch:leaf2", "power:feed-a",
                        "power:feed-b", "disk:pve3/sda"}  # fmt: skip


def test_pairs_only_report_new_combinations(fixed):
    inv = parse(fixed)
    singles = {f.targets[0] for f in audit(inv)}
    pairs = [f for f in audit(inv, pairs=True) if len(f.targets) == 2]
    assert ("switch:leaf1", "switch:leaf2") in {f.targets for f in pairs}
    assert not any(set(f.targets) & singles for f in pairs)


def test_regressions_only_show_what_got_worse(demo, fixed):
    before, after = parse(fixed), parse(DEMO)
    assert "switch:mgmt1" in {f.targets[0] for f in regressions(before, after)}
    assert regressions(after, before) == []
    assert regressions(after, after) == []


def test_cli_fail_json(capsys):
    assert main(["fail", "-i", "demo", "host:pve2", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["guests"]["101"]["state"] == "restarted"


def test_cli_exit_codes(tmp_path, capsys):
    assert main(["fail", "-i", "demo", "switch:leaf1", "--exit-code"]) == 1
    assert main(["fail", "-i", "demo", "host:pve2", "--exit-code"]) == 0
    assert main(["audit", "-i", "demo", "--fail-on", "high"]) == 1
    assert main(["fail", "-i", "demo", "switch:nope"]) == 2
    assert main(["check", "-i", str(tmp_path / "none.yaml")]) == 2
    assert "cannot read" in capsys.readouterr().err


def test_cli_diff_gate(tmp_path, fixed, capsys):
    good, bad = tmp_path / "good.yaml", tmp_path / "bad.yaml"
    good.write_text(yaml.safe_dump(fixed))
    assert main(["demo", str(bad)]) == 0
    assert main(["diff", str(good), str(bad), "--fail-on", "low"]) == 1
    assert main(["diff", str(bad), str(good), "--fail-on", "low"]) == 0
    assert main(["demo", str(bad)]) == 2  # never overwrites
