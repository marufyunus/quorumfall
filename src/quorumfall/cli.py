"""Command line entry point."""

from __future__ import annotations

import argparse
import json
import os
import sys
from importlib import resources
from pathlib import Path

import yaml

from quorumfall import __version__, inventory, lldp, render
from quorumfall.audit import LEVELS, Finding, audit, regressions
from quorumfall.proxmox import Discovery, HttpApi, ProxmoxError
from quorumfall.simulate import State, UnknownTarget, simulate, targets

EXIT_OK, EXIT_FINDINGS, EXIT_USAGE = 0, 1, 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quorumfall", description="Simulate infrastructure failures before they happen."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--no-color", action="store_true", help="never use colour")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, text: str, *, file: bool = True) -> argparse.ArgumentParser:
        cmd = sub.add_parser(name, help=text, description=text)
        if file:
            cmd.add_argument("-i", "--inventory", required=True, help="inventory file, or 'demo'")
        return cmd

    demo = add("demo", "Write the bundled example inventory.", file=False)
    demo.add_argument("output", nargs="?", default="-", help="file to create (default: stdout)")
    add("check", "Validate an inventory.")
    add("targets", "List everything that can be failed.")
    fail = add("fail", "Fail one or more components together.")
    fail.add_argument("target", nargs="+", help="for example switch:leaf1 or disk:pve1/sda")
    fail.add_argument("--json", action="store_true")
    fail.add_argument("--exit-code", action="store_true", help="exit 1 if any guest goes down")
    aud = add("audit", "Find single points of failure.")
    aud.add_argument("--pairs", action="store_true", help="also test every pair of failures")
    diff = add("diff", "Show single points of failure that a change adds.", file=False)
    diff.add_argument("before")
    diff.add_argument("after")
    for cmd in (aud, diff):
        cmd.add_argument("--json", action="store_true")
        cmd.add_argument(
            "--fail-on", choices=LEVELS, help="exit 1 if a finding is at or above this level"
        )
    disc = add("discover", "Build an inventory from the Proxmox VE API.", file=False)
    disc.add_argument("url", help="for example https://pve1.example.com:8006")
    disc.add_argument("-o", "--output", default="-")
    disc.add_argument("--lldp", type=Path, help="folder of <host>.json files from lldpcli")
    disc.add_argument("--ca-file", help="CA certificate, usually /etc/pve/pve-root-ca.pem")
    disc.add_argument("--insecure", action="store_true", help="skip certificate checks")
    return parser


def _demo_text() -> str:
    return resources.files("quorumfall").joinpath("demo.yaml").read_text(encoding="utf-8")


def _load(name: str) -> inventory.Inventory:
    if name == "demo" and not Path(name).exists():
        return inventory.parse(yaml.safe_load(_demo_text()))
    return inventory.load(name)


def _write(output: str, text: str) -> None:
    if output == "-":
        sys.stdout.write(text)
        return
    try:
        with open(output, "x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        raise inventory.InventoryError([f"{output} already exists, not overwriting it"]) from None
    print(f"wrote {output}", file=sys.stderr)


def _report(
    findings: list[Finding], args: argparse.Namespace, paint: render.Painter, empty: str
) -> int:
    if args.json:
        print(json.dumps([render.finding_json(f) for f in findings], indent=2))
    else:
        print(render.findings_text(findings, paint, empty))
    if args.fail_on:
        limit = LEVELS.index(args.fail_on)
        if any(LEVELS.index(f.level) >= limit for f in findings):
            return EXIT_FINDINGS
    return EXIT_OK


def _discover(args: argparse.Namespace) -> int:
    token = os.environ.get("QUORUMFALL_TOKEN", "")
    if not token:
        raise ProxmoxError("set QUORUMFALL_TOKEN to user@realm!tokenid=secret")
    api = HttpApi(args.url, token, ca_file=args.ca_file, insecure=args.insecure)
    discovery = Discovery(api, lldp.read_dir(args.lldp) if args.lldp else None)
    document = discovery.run()
    inventory.parse(document)
    _write(args.output, yaml.safe_dump(document, sort_keys=False))
    for note in discovery.notes:
        print(f"note: {note}", file=sys.stderr)
    return EXIT_OK


def _run(args: argparse.Namespace) -> int:
    colour = sys.stdout.isatty() and not args.no_color and "NO_COLOR" not in os.environ
    paint = render.Painter(colour)
    if args.command == "demo":
        _write(args.output, _demo_text())
        return EXIT_OK
    if args.command == "discover":
        return _discover(args)
    if args.command == "diff":
        found = regressions(_load(args.before), _load(args.after))
        return _report(found, args, paint, "No new single points of failure.")

    inv = _load(args.inventory)
    if args.command == "check":
        print(
            f"{inv.name}: {len(inv.hosts)} hosts, {len(inv.switches)} switches, "
            f"{len(inv.storages)} storages, {len(inv.guests)} guests, "
            f"{len(targets(inv))} failure targets"
        )
        return EXIT_OK
    if args.command == "targets":
        print("\n".join(targets(inv)))
        return EXIT_OK
    if args.command == "audit":
        found = audit(inv, pairs=args.pairs)
        return _report(found, args, paint, "No single points of failure found.")
    result = simulate(inv, args.target)
    if args.json:
        print(json.dumps(render.result_json(result), indent=2))
    else:
        print(render.result_text(inv, result, paint))
    return EXIT_FINDINGS if args.exit_code and result.guests_in(State.DOWN) else EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return _run(args)
    except inventory.InventoryError as exc:
        for problem in exc.problems:
            print(f"error: {problem}", file=sys.stderr)
    except (UnknownTarget, ProxmoxError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
    return EXIT_USAGE
