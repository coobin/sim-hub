"""Keep a LuatOS USB SIP endpoint local to one Linux host and one USB port.

Run on the PBX host. NetworkManager must already own the dedicated host
address with never-default set. No DHCP client, default route or IP forwarding
is needed. Only learn a /32 from the USB neighbor sending SIP to this host.
"""

import argparse
import ipaddress
import json
from pathlib import Path
import re
import signal
import subprocess
import time

# LuatOS advances by two per dialog, then wraps to 1024 after 65534.
# The odd-numbered companion port is RTCP. Only map the learned USB peer.
MODULE_RTP = "1024:65535"


def run(*args, check=True):
    return subprocess.run(args, capture_output=True, text=True, check=check, timeout=6)


def usb_net(config):
    base = Path("/sys/bus/usb/devices") / config.slot
    if not base.exists():
        return None
    if any(
        (base / k).read_text().strip() != v
        for k, v in [("idVendor", "19d1"), ("idProduct", "0001")]
    ):
        return None
    ports = list(Path(str(base) + ":1.0/net").glob("*"))
    if len(ports) == 1:
        name = ports[0].name
        if (
            " " + config.host + "/"
            in run("ip", "-4", "-o", "address", "show", "dev", name).stdout
        ):
            return name


def peer_for(config, iface, counts=None, current=None):
    # Pin to a directly learned neighbor and the exact UDP flow. Never use
    # the SIP Contact header for route selection.
    neighbors = set()
    for row in Path("/proc/net/arp").read_text().splitlines()[1:]:
        addr, _, flags, _, _, dev = row.split()
        if dev == iface and int(flags, 16) & 2:
            neighbors.add(addr)
    if not neighbors:
        return None
    candidates = {}
    observed = {}
    with open("/proc/net/nf_conntrack") as flows:
        for line in flows:
            if (
                f" dst={config.host} sport={config.source} dport={config.port} "
                not in line
            ):
                continue
            fields = line.split()
            if fields[2] != "udp" or not fields[5].startswith("src="):
                continue
            peer = fields[5][4:]
            if peer in (config.host, config.pbx):
                continue
            if ipaddress.IPv4Address(peer) not in config.peers:
                continue
            # Only the original direction counts. An OPTIONS request sent by
            # the PBX can renew the timeout of an obsolete flow for minutes.
            received = None
            if len(fields) > 9 and fields[9].startswith("packets="):
                received = int(fields[9].split("=")[1])
            observed[peer] = received
            if peer in neighbors:
                candidates[peer] = int(fields[4])
    if counts is not None:
        active = {
            ip for ip in candidates if ip not in counts or observed[ip] != counts[ip]
        }
        counts.clear()
        counts.update(observed)
        if current in active:
            return current
        if active:
            return max(active, key=candidates.get)
        if current:
            return current if current in candidates else None
    return max(candidates, key=candidates.get, default=None)


def rule(config, iface, add, peer=None):
    args = ("iptables", "-w", "3", "-t", "nat")
    tag = ("-m", "comment", "--comment", "simhub-usb-" + config.slot)
    incoming = (
        "PREROUTING",
        "-i",
        iface,
        "-s",
        peer or str(config.peers),
        "-d",
        config.host,
        "-p",
        "udp",
    )
    if peer is None:
        # SIP must work before the first registration can be observed.
        specs = (
            (
                *incoming,
                "--sport",
                config.source,
                "--dport",
                config.port,
                *tag,
                "-j",
                "DNAT",
                "--to-destination",
                config.pbx + ":" + config.port,
            ),
        )
    else:
        # Asterisk binds media to the SIP transport address. Handle either
        # side sending first, with conntrack handling the reverse direction.
        specs = (
            (
                *incoming,
                "--sport",
                config.module_rtp,
                "--dport",
                config.rtp,
                *tag,
                "-j",
                "DNAT",
                "--to-destination",
                config.pbx,
            ),
            (
                "POSTROUTING",
                "-o",
                iface,
                "-s",
                config.pbx,
                "-d",
                peer,
                "-p",
                "udp",
                "--sport",
                config.rtp,
                "--dport",
                config.module_rtp,
                *tag,
                "-j",
                "SNAT",
                "--to-source",
                config.host,
            ),
        )
    for spec in specs:
        exists = run(*args, "-C", *spec, check=False).returncode == 0
        if exists != add:
            run(*args, "-I" if add else "-D", *spec)


def route(config, iface, peer, add):
    spec = (
        peer + "/32",
        "dev",
        iface,
        "src",
        config.host,
        "proto",
        "static",
        "metric",
        "42781",
    )
    if not add:
        run("ip", "route", "del", *spec, check=False)
        return
    # Do not shadow a LAN, VPN, Docker network, or any existing non-default route.
    matches = json.loads(
        run("ip", "-j", "-4", "route", "show", "match", peer + "/32").stdout
    )
    if any(
        r["dst"] == peer
        and r.get("dev") == iface
        and r.get("metric") == 42781
        and r.get("prefsrc") == config.host
        for r in matches
    ):
        return
    if any(r["dst"] != "default" for r in matches):
        if not any(r.get("dev") == iface and r.get("scope") == "link" for r in matches):
            raise RuntimeError("USB peer conflicts with an existing route")
        return
    run("ip", "route", "add", *spec)
    print("SIP return route installed on", iface, flush=True)


def remove_peer(config, iface, peer):
    rule(config, iface, False, peer)
    route(config, iface, peer, False)


def serve(config):
    iface = current = None
    counts = {}
    ticks = 0
    try:
        while True:
            try:
                dev = usb_net(config) if not iface or ticks % 5 == 0 else iface
                if dev != iface:
                    if iface:
                        if current:
                            remove_peer(config, iface, current)
                        rule(config, iface, False)
                    iface, current, ticks = dev, None, 0
                    counts.clear()
                if iface:
                    if ticks % 30 == 0:
                        rule(config, iface, True)
                    peer = peer_for(config, iface, counts, current)
                    if peer and (peer != current or ticks % 15 == 0):
                        route(config, iface, peer, True)
                        if current and peer != current:
                            remove_peer(config, iface, current)
                        current = peer
                        rule(config, iface, True, current)
                ticks += 1
            except (OSError, subprocess.SubprocessError, RuntimeError) as e:
                print("USB SIP retry:", str(e), flush=True)
                ticks = 0
                time.sleep(2)
            time.sleep(1 if current else 0.5)
    finally:
        if iface:
            if current:
                remove_peer(config, iface, current)
            rule(config, iface, False)


def stop(*_):
    raise SystemExit


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--slot", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--pbx", required=True)
    parser.add_argument("--peers", required=True, type=ipaddress.IPv4Network)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--source", type=int, default=5062)
    parser.add_argument("--rtp", default="18000:18019")
    parser.add_argument("--module-rtp", default=MODULE_RTP)
    cfg = parser.parse_args()
    for r in (cfg.rtp, cfg.module_rtp):
        if not re.fullmatch(r"[0-9]+:[0-9]+", r):
            parser.error("expected a UDP port range")
        first, last = map(int, r.split(":"))
        if not 0 < first <= last < 65536:
            parser.error("invalid UDP port range")
    if not re.fullmatch(r"\d+-\d+(\.\d+)*", cfg.slot):
        parser.error("invalid USB slot")
    for key in (cfg.pbx, cfg.host):
        ipaddress.IPv4Address(key)
    if not cfg.peers.is_private or cfg.peers.prefixlen < 8:
        parser.error("private IPv4 prefix required")
    cfg.port, cfg.source = str(cfg.port), str(cfg.source)
    signal.signal(signal.SIGTERM, stop)
    serve(cfg)
