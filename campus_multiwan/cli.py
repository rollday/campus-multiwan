import argparse
from getpass import GetPassWarning
import json
import os
from pathlib import Path
import subprocess
import sys

from .config import Config
from . import network
from .portal import Portal


def status():
    state = network.read_state()
    if state is None:
        raise RuntimeError("No campus-multiwan runtime is present")
    result = {
        "ready": state["ready"],
        "lan": {"port": state["lan_port"], "gateway": state["gateway"], "namespace": state["router"]},
        "wans": {},
    }
    for index, (label, ns) in enumerate(state["wans"].items(), 1):
        result["wans"][label] = {
            "namespace": ns,
            "interface": network.uplink(index),
            "ipv4": network.interface_ipv4(ns, network.uplink(index)) if state["ready"] else [],
            "online": label in state["online"],
        }
    print(json.dumps(result, indent=2))


def portal_command(action, label):
    if label not in [f"wan{number}" for number in range(1, 9)]:
        raise ValueError("Choose a WAN such as wan1")
    with network.lock(f"{label}.lock"):
        state = network.read_state()
        if state is None or not state["ready"]:
            raise RuntimeError("Start the router and wait for the WAN interfaces to appear")
        if label not in state["wans"]:
            raise ValueError(f"{label} is not configured")
        return subprocess.run([
            "ip", "netns", "exec", state["wans"][label], sys.executable,
            str(Path(sys.argv[0]).resolve()), "_portal", action, network.uplink(int(label[3:])),
            state["portal_origin"], state["probe_url"], state["probe_ip"],
        ]).returncode


def portal_worker(action, interface, origin, probe_url, probe_ip):
    addresses = network.interface_ipv4(None, interface)
    if not addresses:
        raise RuntimeError("This WAN has not received an IPv4 DHCP lease yet")
    client = Portal(origin, probe_url, probe_ip)
    if action == "login":
        client.login()
    elif action == "logout":
        client.logout(addresses)
    else:
        raise ValueError("Choose login or logout")


def main():
    try:
        return dispatch()
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired, GetPassWarning, EOFError) as exc:
        print(f"campus-multiwan: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def dispatch():
    if len(sys.argv) == 7 and sys.argv[1] == "_portal":
        portal_worker(*sys.argv[2:])
        return 0

    parser = argparse.ArgumentParser(description="Route an IPv4 LAN over multiple campus WAN sessions")
    parser.add_argument("--config", type=Path, default=Path("/etc/campus-multiwan.toml"))
    commands = parser.add_subparsers(dest="action", required=True)
    for action, description in (
        ("check", "validate the configuration"),
        ("run", "start the isolated router in the foreground"),
        ("status", "show LAN configuration and WAN health"),
        ("cleanup", "recover runtime resources after the router stops"),
    ):
        commands.add_parser(action, help=description)
    for action in ("login", "logout"):
        command = commands.add_parser(action, help=f"{action} on one WAN via the Ruijie portal")
        command.add_argument("wan")
    args = parser.parse_args()

    if args.action == "check":
        config = Config.load(args.config)
        print(f"Configuration valid. {len(config.macs)} WANs, LAN {config.lan}.")
        return 0
    if os.geteuid() != 0:
        raise RuntimeError("This command requires root")
    if args.action == "status":
        status()
    elif args.action in ("login", "logout"):
        return portal_command(args.action, args.wan)
    else:
        with network.lock("router.lock"):
            if args.action == "run":
                network.run(Config.load(args.config))
            else:
                network.cleanup()
    return 0
