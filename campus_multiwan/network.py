from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
import fcntl
from itertools import islice
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
from threading import Event
from urllib.parse import urlsplit


RUNTIME = Path("/run/campus-multiwan")
STATE = RUNTIME / "state.json"
NFT_TABLE = "campus_multiwan"
PROBE_INTERVAL = 5


def command(*args, namespace=None, data=None, check=True, timeout=15):
    prefix = ["ip", "netns", "exec", namespace] if namespace else []
    result = subprocess.run(
        [*prefix, *map(str, args)],
        input=data, capture_output=True, text=True, timeout=timeout,
    )
    if check and result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"{namespace or 'host'}: {args[0]}: {detail}")
    return result


def ip(namespace, *args, **options):
    qualifier = ("-n", namespace) if namespace else ()
    return command("ip", *qualifier, *args, **options)


def interface_ipv4(namespace, name):
    rows = json.loads(ip(namespace, "-j", "-4", "addr", "show", "dev", name).stdout)
    return [p["local"] for row in rows for p in row.get("addr_info", [])]


def host_netns():
    return os.stat("/proc/self/ns/net").st_ino


@contextmanager
def lock(name):
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    attributes = RUNTIME.stat()
    if RUNTIME.is_symlink() or attributes.st_uid != 0 or attributes.st_mode & 0o077:
        raise RuntimeError("The runtime directory must belong to root with mode 0700")
    with (RUNTIME / name).open("a") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("A conflicting campus-multiwan operation is running") from None
        yield


def read_state():
    try:
        state = json.loads(STATE.read_text())
    except FileNotFoundError:
        return None
    if state["host_netns"] != host_netns():
        raise RuntimeError("This runtime was started from another network namespace")
    return state


def write_state(state):
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state) + "\n")
    temporary.replace(STATE)


def uplink(index):
    return f"cmw-w{index}"


def transit_port(index):
    return f"cmw-t{index}"


def nft(namespace, rules):
    command("nft", "-f", "-", namespace=namespace, data=rules)


def make_namespace(namespace):
    ip(None, "netns", "add", namespace)
    ip(namespace, "link", "set", "lo", "up")
    values = {
        "net.ipv4.ip_forward": 1,
        "net.ipv4.conf.all.rp_filter": 0,
        "net.ipv4.conf.default.rp_filter": 0,
        "net.ipv4.conf.all.send_redirects": 0,
        "net.ipv4.conf.default.send_redirects": 0,
    }
    if Path("/proc/sys/net/ipv6").is_dir():
        for scope in ("all", "default"):
            values[f"net.ipv6.conf.{scope}.disable_ipv6"] = 1
    command("sysctl", "-qw", *(f"{key}={value}" for key, value in values.items()), namespace=namespace)


def configure_interface(namespace, interface, address):
    ip(namespace, "-4", "addr", "add", str(address), "dev", interface)
    ip(namespace, "link", "set", interface, "up")


def setup_wan(router, namespace, index, config, transit):
    outer = uplink(index)
    inner = "cmw-router"
    peer = transit_port(index)
    router_ip, wan_ip = transit.hosts()
    ip(
        None, "link", "add", "link", config.wan_port, "name", outer, "netns", namespace,
        "address", config.macs[index - 1], "type", "macvlan", "mode", "bridge",
    )
    ip(namespace, "link", "set", outer, "up")
    ip(router, "link", "add", peer, "type", "veth", "peer", "name", inner, "netns", namespace)
    configure_interface(router, peer, f"{router_ip}/30")
    configure_interface(namespace, inner, f"{wan_ip}/30")
    ip(namespace, "-4", "route", "add", config.lan.network, "via", router_ip, "dev", inner)

    table = 100 + index
    ip(router, "-4", "route", "add", "table", table, transit, "dev", peer, "scope", "link")
    ip(router, "-4", "route", "add", "table", table, "default", "via", wan_ip, "dev", peer)
    ip(router, "-4", "rule", "add", "pref", table, "iif", config.lan_port, "fwmark", index, "lookup", table)
    nft(namespace, f"""
table ip {NFT_TABLE} {{
    chain input {{
        type filter hook input priority filter; policy drop;
        iifname "lo" accept
        ct state {{ established, related }} accept
        iifname "{outer}" udp sport 67 udp dport 68 accept
    }}
    chain forwarding {{
        type filter hook forward priority filter; policy drop;
        iifname "{inner}" ip saddr {config.lan.network} oifname "{outer}" ct state {{ new, established, related }} accept
        iifname "{outer}" oifname "{inner}" ip daddr {config.lan.network} ct state {{ established, related }} accept
    }}
    chain nat {{
        type nat hook postrouting priority srcnat; policy accept;
        ip saddr {config.lan.network} oifname "{outer}" counter masquerade
    }}
}}
""")


def setup_router(namespace, config):
    port = config.lan_port
    net = config.lan.network
    transits = ", ".join(f'"{transit_port(index)}"' for index in range(1, len(config.macs) + 1))
    nft(namespace, f"""
table ip {NFT_TABLE} {{
    chain select_wan {{
    }}
    chain classify {{
        type filter hook prerouting priority mangle; policy accept;
        iifname "{port}" ip saddr {net} fib daddr type != local ct state new ct mark 0 jump select_wan
        iifname "{port}" ip saddr {net} meta mark set ct mark
    }}
    chain input {{
        type filter hook input priority filter; policy drop;
        iifname "lo" accept
        iifname "{port}" udp sport 68 udp dport 67 accept
        iifname "{port}" ip saddr {net} ip protocol icmp icmp type echo-request accept
    }}
    chain forwarding {{
        type filter hook forward priority filter; policy drop;
        iifname "{port}" ip saddr {net} ip daddr != {{ {net}, {config.transit} }} oifname {{ {transits} }} ct state {{ new, established, related }} accept
        iifname {{ {transits} }} oifname "{port}" ip daddr {net} ct state {{ established, related }} accept
    }}
}}
""")


def select_wans(namespace, indexes):
    # Keep existing connection marks when replacing the policy for new flows.
    chain = f"ip {NFT_TABLE} select_wan"
    rules = f"flush chain {chain}\n"
    if len(indexes) == 1:
        rules += f"add rule {chain} ct mark set {indexes[0]}\n"
    elif indexes:
        table = ", ".join(f"{slot} : {index}" for slot, index in enumerate(indexes))
        rules += f"add rule {chain} ct mark set numgen inc mod {len(indexes)} map {{ {table} }}\n"
    nft(namespace, rules)


def probe(namespace, url, address):
    endpoint = urlsplit(url)
    resolve = f"{endpoint.hostname}:{endpoint.port or 80}:{address}"
    try:
        result = command(
            "curl", "-q", "-4", "--noproxy", "*", "--silent", "--max-time", "4",
            "--resolve", resolve, "--output", "/dev/null", "--write-out", "%{http_code}", url,
            namespace=namespace, check=False, timeout=6,
        )
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0 and result.stdout == "204"


def preflight(config):
    for tool in ("ip", "nft", "sysctl", "dhcpcd", "dnsmasq", "curl"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"Install {tool} before starting the service")
    interfaces = json.loads(ip(None, "-j", "address", "show").stdout)
    by_name = {entry["ifname"]: entry for entry in interfaces}
    for port in (config.wan_port, config.lan_port):
        if port not in by_name or by_name[port]["link_type"] != "ether" or by_name[port].get("master"):
            raise RuntimeError(f"Use a dedicated Ethernet interface for {port}")
    if "UP" not in by_name[config.wan_port]["flags"]:
        raise RuntimeError(f"Bring up the WAN parent {config.wan_port} before starting")
    lan = by_name[config.lan_port]
    if any(addr["family"] != "inet6" or addr["scope"] != "link" for addr in lan["addr_info"]):
        raise RuntimeError(f"Remove the existing IP configuration on the dedicated LAN port {config.lan_port}")
    if {entry.get("address") for entry in interfaces}.intersection(config.macs):
        raise RuntimeError("A virtual WAN MAC matches an existing host interface")
    return "UP" in lan["flags"]


def cleanup():
    state = read_state()
    if state is None:
        return
    state["ready"] = False
    state["online"] = []
    write_state(state)
    router = state["router"]
    namespaces = [router, *state["wans"].values()]
    present = {ns for ns in namespaces if Path("/run/netns", ns).exists()}
    for ns in present:
        if ip(None, "netns", "pids", ns).stdout.strip():
            raise RuntimeError(f"Close other processes in {ns} before running cleanup")
    lan = state["lan_port"]
    if router in present and ip(router, "link", "show", "dev", lan, check=False).returncode == 0:
        ip(router, "-4", "addr", "flush", "dev", lan)
        ip(router, "link", "set", lan, "down")
        ip(router, "link", "set", lan, "netns", os.getpid())
        if state["lan_was_up"]:
            ip(None, "link", "set", lan, "up")
    for ns in reversed(namespaces):
        if ns in present:
            ip(None, "netns", "delete", ns)
    STATE.unlink()


def start_process(namespace, *args):
    return subprocess.Popen(
        ["ip", "netns", "exec", namespace, *args], stdin=subprocess.DEVNULL, start_new_session=True,
    )


def stop_processes(processes):
    for proc in processes:
        if proc.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
    for proc in processes:
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=3)


def run(config):
    if read_state() is not None:
        raise RuntimeError("An earlier runtime exists. Stop the service and run cleanup first.")
    lan_was_up = preflight(config)
    resolved_probe = config.resolve_probe()
    session = "cmw-" + secrets.token_hex(6)
    router = f"{session}-lan"
    wans = {f"wan{index}": f"{session}-wan{index}" for index in range(1, len(config.macs) + 1)}
    if any(Path("/run/netns", ns).exists() for ns in (router, *wans.values())):
        raise RuntimeError("A requested namespace name is occupied")
    state = {
        "host_netns": host_netns(), "router": router, "wans": wans,
        "lan_port": config.lan_port, "lan_was_up": lan_was_up, "gateway": str(config.lan.ip),
        "portal_origin": config.portal_origin, "probe_url": config.probe_url, "probe_ip": resolved_probe,
        "ready": False, "online": [],
    }
    processes = []
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    write_state(state)
    try:
        make_namespace(router)
        ip(None, "link", "set", config.lan_port, "netns", router)
        configure_interface(router, config.lan_port, config.lan)
        setup_router(router, config)
        subnets = islice(config.transit.subnets(new_prefix=30), len(wans))
        for index, (ns, transit) in enumerate(zip(wans.values(), subnets), 1):
            make_namespace(ns)
            setup_wan(router, ns, index, config, transit)
            processes.append(start_process(
                ns, "dhcpcd", "-4", "-B", "-L", "-f", "/dev/null", "-c", "/bin/true",
                "-t", "0", "-I", f"01:{config.macs[index - 1]}", uplink(index),
            ))
        processes.append(start_process(
            router, "dnsmasq", "--keep-in-foreground", "--conf-file=/dev/null",
            "--port=0", "--no-resolv", "--no-hosts", f"--interface={config.lan_port}",
            "--bind-interfaces", "--dhcp-authoritative", "--leasefile-ro",
            f"--dhcp-range={config.dhcp_start},{config.dhcp_end},{config.lan.network.netmask},5m",
            f"--dhcp-option=3,{config.lan.ip}",
            "--dhcp-option=6," + ",".join(map(str, config.dns)),
        ))
        state["ready"] = True
        write_state(state)
        print(f"LAN ready on {config.lan_port}, gateway {config.lan.ip}. Run status for WAN health.", flush=True)
        with ThreadPoolExecutor(max_workers=len(wans)) as workers:
            while not stop.is_set():
                if any(child.poll() is not None for child in processes):
                    raise RuntimeError("A DHCP process stopped. Check its service logs.")
                checks = [workers.submit(probe, ns, config.probe_url, resolved_probe) for ns in wans.values()]
                online = [label for label, job in zip(wans, checks) if job.result()]
                if online != state["online"]:
                    select_wans(router, [int(label[3:]) for label in online])
                    state["online"] = online
                    write_state(state)
                    print("WANs passing the Internet probe:", ", ".join(online) or "none", flush=True)
                stop.wait(PROBE_INTERVAL)
    finally:
        state["ready"] = False
        write_state(state)
        try:
            stop_processes(processes)
        finally:
            cleanup()
