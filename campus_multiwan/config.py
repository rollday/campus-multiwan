from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
import re
import subprocess
import tomllib
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Config:
    wan_port: str
    lan_port: str
    lan: IPv4Interface
    dhcp_start: IPv4Address
    dhcp_end: IPv4Address
    dns: tuple[IPv4Address, ...]
    transit: IPv4Network
    macs: tuple[str, ...]
    portal_origin: str
    probe_url: str
    probe_ip: IPv4Address | None

    @classmethod
    def load(cls, path):
        with path.open("rb") as source:
            data = tomllib.load(source)
        try:
            dns = tuple(IPv4Address(value) for value in data["dns_servers"])
            macs = tuple(normalize_mac(record["mac"]) for record in data["wan"])
            probe_ip = data.get("probe_ip")
            config = cls(
                interface_name(data["wan_port"]),
                interface_name(data["lan_port"]),
                IPv4Interface(data["lan_address"]),
                IPv4Address(data["dhcp_start"]),
                IPv4Address(data["dhcp_end"]),
                dns,
                IPv4Network(data["transit_network"]),
                macs,
                validate_url(data["portal_origin"], portal=True),
                validate_url(data["probe_url"], portal=False),
                IPv4Address(probe_ip) if probe_ip is not None else None,
            )
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Missing or invalid configuration field: {exc}") from None
        config.validate()
        return config

    def validate(self):
        if self.wan_port == self.lan_port:
            raise ValueError("WAN and LAN must use different ports")
        if not 1 <= len(self.macs) <= 8 or len(set(self.macs)) != len(self.macs):
            raise ValueError("Configure 1–8 WANs with distinct MAC addresses")
        if not 1 <= len(self.dns) <= 3:
            raise ValueError("Configure 1–3 IPv4 DNS servers")
        network = self.lan.network
        if not (
            network.network_address < self.dhcp_start <= self.dhcp_end < network.broadcast_address
            and network.network_address < self.lan.ip < network.broadcast_address
            and not self.dhcp_start <= self.lan.ip <= self.dhcp_end
        ):
            raise ValueError("Use a LAN host address and a DHCP pool that excludes it")
        if self.transit.overlaps(network) or self.transit.num_addresses < 4 * len(self.macs):
            raise ValueError("Use a separate transit network with one /30 per WAN")

    def resolve_probe(self):
        host = urlsplit(self.probe_url).hostname
        if self.probe_ip:
            return str(self.probe_ip)
        try:
            return str(IPv4Address(host))
        except ValueError:
            pass
        try:
            result = subprocess.run(
                ["getent", "ahostsv4", host], capture_output=True, text=True, timeout=5
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("Probe DNS timed out. Set probe_ip in the configuration.") from None
        if result.returncode != 0 or not result.stdout.strip():
            raise RuntimeError("Probe DNS failed. Set probe_ip in the configuration.")
        return str(IPv4Address(result.stdout.split()[0]))


def interface_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}", value):
        raise ValueError("Enter a Linux interface name of up to 15 characters")
    if value == "lo" or value.startswith("cmw-"):
        raise ValueError("Use an Ethernet port outside the reserved cmw- interface names")
    return value


def normalize_mac(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", value):
        raise ValueError("Invalid WAN MAC address")
    if int(value[:2], 16) & 3 != 2:
        raise ValueError("WAN MACs must be locally administered unicast addresses")
    return value.lower()


def validate_url(value, *, portal):
    if not isinstance(value, str) or any(ord(char) < 33 or ord(char) > 126 for char in value):
        raise ValueError("Use a URL without whitespace")
    url = urlsplit(value)
    if url.username or url.password or url.fragment or not url.hostname:
        raise ValueError("Use a URL without credentials or fragments")
    port = url.port
    if port == 0:
        raise ValueError("Use a positive URL port")
    if portal:
        if url.scheme not in ("http", "https") or url.path not in ("", "/") or url.query:
            raise ValueError("portal_origin must be an HTTP(S) origin")
        IPv4Address(url.hostname)
        return f"{url.scheme}://{url.netloc}"
    if url.scheme != "http" or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", url.hostname):
        raise ValueError("probe_url must be an HTTP URL with an IPv4 address or DNS hostname")
    return value
