#!/usr/bin/env python3
"""Independent, persistent IPv4 IPIP-over-FOU tunnel manager for DELTA."""
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

CONFIG = Path("/etc/delta-fou")
RUNTIME = Path("/run/delta-fou")
UNIT = Path("/etc/systemd/system/delta-fou@.service")
PROGRAM = "/usr/local/lib/rclocall/fou_manager.py"
OFFLINE = Path("/usr/local/lib/rclocall/.offline")
SERVICE = """[Unit]
Description=DELTA IPIP over FOU tunnel %i
Wants=network-online.target
After=network-online.target ufw.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/python3 /usr/local/lib/rclocall/fou_manager.py up %i
ExecStop=/usr/bin/python3 /usr/local/lib/rclocall/fou_manager.py down %i
TimeoutStartSec=90
TimeoutStopSec=30
[Install]
WantedBy=multi-user.target
"""


def run(*args, check=True, capture=False, timeout=30):
    p = subprocess.run(args, text=True, capture_output=capture, timeout=timeout)
    if check and p.returncode:
        raise RuntimeError("Command failed: " + " ".join(args) +
                           (": " + p.stderr.strip() if capture and p.stderr else ""))
    return p


def ipjson(*args):
    return json.loads(run("ip", "-j", *args, capture=True).stdout)


def valid_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,9}", name):
        raise ValueError("Name must have 1-10 lowercase letters, digits or hyphens.")
    return name


def device(name):
    return "dfou-" + valid_name(name)


def unit(name):
    return "delta-fou@" + valid_name(name) + ".service"


def cfgpath(name):
    return CONFIG / (valid_name(name) + ".json")


def statepath(name):
    return RUNTIME / (valid_name(name) + ".json")


def write_file(path, content):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".delta-fou-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def write_json(path, data):
    write_file(path, json.dumps(data, indent=2) + "\n")


def validate(c):
    valid_name(c["name"])
    local = ipaddress.IPv4Address(c["local"])
    remote = ipaddress.IPv4Address(c["remote"])
    if local == remote or any(a.is_unspecified or a.is_loopback or a.is_multicast or
                              a.is_link_local or a == ipaddress.IPv4Address("255.255.255.255")
                              for a in (local, remote)):
        raise ValueError("Use distinct, usable IPv4 endpoints.")
    network = ipaddress.IPv4Network(c["network"], strict=True)
    if network.prefixlen != 30 or not network.subnet_of(ipaddress.IPv4Network("10.0.0.0/8")):
        raise ValueError("Tunnel network must be a /30 within 10.0.0.0/8.")
    if local in network or remote in network:
        raise ValueError("Tunnel subnet must not include the outer endpoints.")
    if c["role"] not in ("iran", "foreign"):
        raise ValueError("Invalid role.")
    if type(c["port"]) is not int or not 1 <= c["port"] <= 65535:
        raise ValueError("UDP port must be 1-65535.")
    if type(c["mtu"]) is not int or (c["mtu"] != 0 and not 576 <= c["mtu"] <= 9000):
        raise ValueError("MTU must be 0 (auto) or 576-9000.")
    if type(c["ufw"]) is not bool:
        raise ValueError("Invalid UFW setting.")
    return c


def addresses(c):
    first, second = list(ipaddress.IPv4Network(c["network"]).hosts())
    if c["role"] == "foreign":
        first, second = second, first
    return str(first), str(second)


def load(name):
    c = validate(json.loads(cfgpath(name).read_text()))
    if c["name"] != name:
        raise ValueError("Config name mismatch.")
    return c


def configs():
    return [load(p.stem) for p in sorted(CONFIG.glob("*.json"))]


def check_conflicts(c, others):
    for other in others:
        if other["name"] == c["name"]:
            continue
        if c["port"] == other["port"]:
            raise ValueError("UDP port is already reserved by another DELTA FOU tunnel.")
        if (c["local"], c["remote"]) == (other["local"], other["remote"]):
            raise ValueError("An IPIP tunnel for this outer endpoint pair already exists in DELTA.")
        if ipaddress.IPv4Network(c["network"]).overlaps(ipaddress.IPv4Network(other["network"])):
            raise ValueError("Tunnel network overlaps another DELTA FOU tunnel.")


def port_args(c):
    # Fixed symmetric UDP ports let the kernel restrict decapsulation to the
    # configured peer IP and source port, rather than accepting arbitrary hosts.
    return ("port", str(c["port"]), "local", c["local"],
            "peer", c["remote"], "peer_port", str(c["port"]))


def link_args(c):
    return ("ip", "link", "add", "name", device(c["name"]), "type", "ipip",
            "local", c["local"], "remote", c["remote"], "mode", "ipip",
            "encap", "fou", "encap-sport", str(c["port"]),
            "encap-dport", str(c["port"]), "encap-csum")


def get_link(dev):
    p = run("ip", "-j", "link", "show", "dev", dev, check=False, capture=True)
    return json.loads(p.stdout)[0] if p.returncode == 0 else None


def preflight(c):
    validate(c)
    check_conflicts(c, configs())
    if get_link(device(c["name"])) is not None:
        raise RuntimeError("Interface already exists; refusing to overwrite it.")
    network = ipaddress.IPv4Network(c["network"])
    assigned = False
    for interface in ipjson("-4", "addr", "show"):
        for a in interface.get("addr_info", []):
            if a.get("family") != "inet":
                continue
            if a["local"] == c["local"]:
                assigned = True
            if network.overlaps(ipaddress.IPv4Interface(
                    a["local"] + "/" + str(a["prefixlen"])).network):
                raise ValueError("Tunnel subnet overlaps existing address on " + interface["ifname"])
    if not assigned:
        raise ValueError("Local endpoint IP is not assigned to this server.")
    for route in ipjson("-4", "route", "show", "table", "main"):
        dst = route.get("dst", "default")
        if dst != "default" and network.overlaps(ipaddress.IPv4Network(dst, strict=False)):
            raise ValueError("Tunnel subnet overlaps existing route: " + dst)
    route = ipjson("-4", "route", "get", c["remote"], "from", c["local"])[0]
    underlay = get_link(route["dev"])
    max_mtu = min(underlay["mtu"], route.get("mtu", underlay["mtu"])) - 28
    if max_mtu < 576:
        raise ValueError("Underlay MTU is too small for FOU.")
    mtu = min(max_mtu, 1472) if c["mtu"] == 0 else c["mtu"]
    if mtu > max_mtu:
        raise ValueError("MTU exceeds underlay limit: " + str(max_mtu))
    return mtu


def ufw_active():
    if not shutil.which("ufw"):
        return False
    p = run("ufw", "status", capture=True, check=False)
    return p.returncode == 0 and "Status: active" in p.stdout


def firewall_tag(c):
    return "delta-fou-" + c["name"]


def firewall_command(c):
    return ("ufw", "allow", "proto", "udp", "from", c["remote"],
            "to", c["local"], "port", str(c["port"]))


def firewall_numbers(c):
    if not shutil.which("ufw"):
        return []
    p = run("ufw", "status", "numbered", capture=True)
    result = []
    for line in p.stdout.splitlines():
        if line.partition("#")[2].strip() == firewall_tag(c):
            match = re.match(r"\[\s*(\d+)\]", line.strip())
            if match:
                result.append(int(match.group(1)))
    return result


def firewall_add(c):
    if not c["ufw"] or not ufw_active():
        return
    if not firewall_numbers(c):
        args = firewall_command(c)
        run("ufw", "insert", "1", *args[1:], "comment", firewall_tag(c))
    # A pre-existing identical rule may cause UFW to skip adding ours. Do not
    # claim ownership of that rule and never delete it.
    if not firewall_numbers(c):
        print("UFW rule already exists or could not be tagged; leaving it unmanaged.")


def firewall_remove(c):
    for number in sorted(firewall_numbers(c), reverse=True):
        run("ufw", "--force", "delete", str(number))


def cleanup(c, state):
    dev = device(c["name"])
    if state.get("link"):
        info = get_link(dev)
        if info is not None:
            if info.get("ifalias") != firewall_tag(c):
                raise RuntimeError("Interface ownership changed; refusing to delete " + dev)
            run("ip", "link", "del", "dev", dev)
        state["link"] = False
        write_json(statepath(c["name"]), state)
    if state.get("port"):
        p = run("ip", "fou", "del", *port_args(c), check=False, capture=True)
        if p.returncode and not re.search(r"No such (file|process)|not found", p.stderr, re.I):
            raise RuntimeError("Cannot remove FOU port: " + p.stderr.strip())
        state["port"] = False
        write_json(statepath(c["name"]), state)
    if state.get("firewall"):
        firewall_remove(c)
        state["firewall"] = False
        write_json(statepath(c["name"]), state)
    statepath(c["name"]).unlink(missing_ok=True)


def up(name):
    c = load(name)
    if statepath(name).exists():
        raise RuntimeError("Previous runtime state exists. Run down/restart first.")
    # modprobe can fail when drivers are built into a custom kernel; the actual
    # netlink commands below determine whether FOU/IPIP is usable.
    run("modprobe", "fou", check=False)
    run("modprobe", "ipip", check=False)
    run("ip", "fou", "show", capture=True)
    mtu = preflight(c)
    state = {"config": c, "port": False, "link": False, "firewall": False}
    write_json(statepath(name), state)
    try:
        run("ip", "fou", "add", "port", str(c["port"]), "ipproto", "4",
            *port_args(c)[2:])
        state["port"] = True
        write_json(statepath(name), state)
        run(*link_args(c))
        try:
            run("ip", "link", "set", "dev", device(name), "alias", firewall_tag(c))
        except Exception:
            run("ip", "link", "del", "dev", device(name))
            raise
        state["link"] = True
        write_json(statepath(name), state)
        local, _ = addresses(c)
        run("ip", "addr", "add", local + "/30", "dev", device(name))
        run("ip", "link", "set", "dev", device(name), "mtu", str(mtu), "up")
        if c["ufw"] and ufw_active():
            state["firewall"] = True
            write_json(statepath(name), state)
            firewall_add(c)
        print("FOU interface ready; peer must be configured separately. MTU:", mtu)
    except Exception:
        cleanup(c, state)
        raise


def down(name):
    path = statepath(name)
    if path.exists():
        state = json.loads(path.read_text())
        c = validate(state["config"])
        if c["name"] != name:
            raise ValueError("Runtime ownership mismatch.")
        cleanup(c, state)


def ensure_service():
    write_file(UNIT, SERVICE)
    UNIT.chmod(0o644)
    run("systemctl", "daemon-reload")


def activate(c):
    validate(c)
    check_conflicts(c, configs())
    name = c["name"]
    path = cfgpath(name)
    previous = load(name) if path.exists() else None
    enabled = run("systemctl", "is-enabled", unit(name), check=False, capture=True).returncode == 0
    active = run("systemctl", "is-active", unit(name), check=False, capture=True).returncode == 0
    ensure_service()
    if previous:
        run("systemctl", "stop", unit(name))
        down(name)
    write_json(path, c)
    try:
        run("systemctl", "enable", "--now", unit(name))
    except Exception as error:
        # Keep the old configuration on an unsuccessful edit.
        run("systemctl", "disable", "--now", unit(name), check=False)
        down(name)
        if previous:
            write_json(path, previous)
            if enabled:
                run("systemctl", "enable", unit(name))
            if active:
                run("systemctl", "start", unit(name))
            print("Previous configuration restored.")
        else:
            path.unlink(missing_ok=True)
        raise error


def remove(c):
    name = c["name"]
    run("systemctl", "disable", "--now", unit(name))
    down(name)
    cfgpath(name).unlink()
    run("systemctl", "reset-failed", unit(name), check=False)
    print("FOU tunnel removed; other DELTA tunnels were not changed.")


def default_local():
    try:
        route = ipjson("-4", "route", "get", "1.1.1.1")[0]
        return route.get("prefsrc") or route.get("src")
    except (RuntimeError, ValueError, IndexError, KeyError):
        return None


def ask(prompt, default=None):
    value = input(prompt + (" [" + str(default) + "]" if default is not None else "") + ": ").strip()
    return value if value or default is None else str(default)


def confirm(prompt):
    return ask(prompt + " (y/N)", "n").lower() in ("y", "yes")


def next_network():
    used = {c["network"] for c in configs()}
    for i in range(256):
        network = "10.77." + str(i) + ".0/30"
        if network not in used:
            return network
    raise ValueError("Choose an unused /30 manually.")


def prompt_config(old=None):
    old = old or {}
    name = old.get("name") or valid_name(ask("Tunnel name", "1"))
    role = ask("Role: 1=Iran, 2=Foreign", "2" if old.get("role") == "foreign" else "1")
    if role not in ("1", "2"):
        raise ValueError("Select role 1 or 2.")
    c = {"name": name, "role": "iran" if role == "1" else "foreign",
         "local": ask("Local server IPv4", old.get("local") or default_local()),
         "remote": ask("Remote server IPv4", old.get("remote")),
         "port": int(ask("UDP port (same on both servers)", old.get("port", 5555))),
         "network": ask("Private subnet (same on both servers)", old.get("network") or next_network()),
         "mtu": int(ask("MTU (0=auto)", old.get("mtu", 0))),
         "ufw": ask("Manage peer-only UFW rule if UFW is active? (y/n)",
                    "y" if old.get("ufw", ufw_active()) else "n").lower() in ("y", "yes")}
    return validate(c)


def choose():
    entries = configs()
    if not entries:
        print("No FOU tunnels installed.")
        return None
    for i, c in enumerate(entries, 1):
        print(str(i) + ") " + c["name"] + " | " + c["remote"] + " | UDP " + str(c["port"]))
    number = ask("Select tunnel (0=back)", "0")
    if number == "0":
        return None
    if not number.isdigit() or not 1 <= int(number) <= len(entries):
        raise ValueError("Invalid selection.")
    return entries[int(number) - 1]


def show_peer(c):
    local, peer = addresses(c)
    print("Local tunnel IP:", local, "| Peer tunnel IP:", peer)
    print("On the other server, install FOU with the opposite role and:")
    print("  Local IPv4:", c["remote"], "| Remote IPv4:", c["local"])
    print("  UDP port:", c["port"], "| Subnet:", c["network"], "| MTU:", c["mtu"])
    print("Allow inbound UDP", c["port"], "from", c["remote"], "in provider/host firewalls.")
    print("If using UFW:", " ".join(firewall_command(c)))
    print("FOU has no encryption or cryptographic authentication.")


def install():
    c = prompt_config()
    if cfgpath(c["name"]).exists():
        raise ValueError("Tunnel name exists. Use Edit Tunnel.")
    show_peer(c)
    if confirm("Install this tunnel"):
        activate(c)
        show_peer(c)
        status(c)


def status(c):
    name = c["name"]
    print(json.dumps(c, indent=2))
    print("Service:")
    run("systemctl", "is-enabled", unit(name), check=False)
    run("systemctl", "is-active", unit(name), check=False)
    print("Interface and packet counters:")
    run("ip", "-s", "-d", "link", "show", "dev", device(name), check=False)
    run("ip", "-4", "addr", "show", "dev", device(name), check=False)
    print("FOU listeners:")
    run("ip", "fou", "show", check=False)
    if get_link(device(name)) is not None:
        _, peer = addresses(c)
        p = run("ping", "-I", device(name), "-c", "4", "-W", "2", peer, check=False)
        print("Peer reachable (ICMP)." if p.returncode == 0 else
              "No ICMP reply: check peer setup, UDP firewalls and underlay.")
    else:
        print("Interface is absent; inspect service logs.")
    print("Logs: journalctl -u " + unit(name) + " -n 50 --no-pager")


def speed_tool():
    if shutil.which("iperf3"):
        return True
    if OFFLINE.exists():
        print("iperf3 is not bundled. Install it from a trusted offline package set.")
        return False
    if not confirm("Install optional iperf3 package"):
        return False
    run("apt-get", "update", timeout=180)
    # Prevent the package from starting a public iperf3 listener.
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
    subprocess.run(["debconf-set-selections"], input="iperf3 iperf3/start_daemon boolean false\n",
                   text=True, check=True, timeout=30)
    subprocess.run(["apt-get", "install", "-y", "iperf3"], env=env, check=True, timeout=180)
    return bool(shutil.which("iperf3"))


def speed(c):
    if get_link(device(c["name"])) is None:
        raise RuntimeError("Start the tunnel first.")
    local, peer = addresses(c)
    print("1) Start temporary test server (Ctrl+C to stop)")
    print("2) Upload test (local -> peer)")
    print("3) Download test (peer -> local)")
    print("4) MTU probe (IPv4, don't fragment)")
    choice = ask("Select", "0")
    if choice == "4":
        info = get_link(device(c["name"]))
        run("ping", "-I", device(c["name"]), "-M", "do", "-s",
            str(info["mtu"] - 28), "-c", "4", "-W", "2", peer, check=False)
        return
    if choice not in ("1", "2", "3") or not speed_tool():
        return
    port = int(ask("iperf3 TCP port", 5201))
    if not 1 <= port <= 65535:
        raise ValueError("Invalid test port.")
    if choice == "1":
        print("Listening on tunnel IP only:", local, "TCP", port)
        print("Allow the peer tunnel IP on this TCP port if blocked by firewall.")
        try:
            run("iperf3", "-s", "-B", local, "-p", str(port), timeout=None)
        except KeyboardInterrupt:
            print("\nTest server stopped.")
    else:
        print("Start the temporary test server on the peer first.")
        args = ["iperf3", "-c", peer, "-B", local, "-p", str(port), "-P", "4", "-t", "30"]
        if choice == "3":
            args.append("-R")
        run(*args, timeout=90)


def settings():
    while True:
        print("\n=== FOU Tunnel Settings ===")
        print("1) Delete Tunnel\n2) Edit Tunnel\n3) Tunnel Status\n4) Restart Tunnel")
        print("5) Speed / MTU Test\n6) Service Logs\n0) Back")
        choice = ask("Select")
        if choice == "0":
            return
        try:
            if choice not in ("1", "2", "3", "4", "5", "6"):
                raise ValueError("Invalid option.")
            c = choose()
            if c is None:
                continue
            if choice == "1":
                if confirm("Delete " + c["name"]):
                    remove(c)
            elif choice == "2":
                updated = prompt_config(c)
                show_peer(updated)
                if confirm("Apply changes (brief tunnel interruption)"):
                    activate(updated)
                    status(updated)
            elif choice == "3":
                status(c)
            elif choice == "4":
                run("systemctl", "stop", unit(c["name"]))
                down(c["name"])
                run("systemctl", "start", unit(c["name"]))
                status(c)
            elif choice == "5":
                speed(c)
            elif choice == "6":
                run("journalctl", "-u", unit(c["name"]), "-n", "50", "--no-pager", check=False)
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as e:
            print("[ERROR]", e)
        input("Press Enter to continue...")


def menu():
    while True:
        if sys.stdout.isatty():
            print("\033[2J\033[H", end="")
        print("=== DELTA / FOU ===")
        print("1) Install Tunnel\n2) Tunnel Settings\n0) Back to Main Menu")
        choice = ask("Select")
        if choice == "0":
            return
        try:
            if choice == "1":
                install()
                input("Press Enter to continue...")
            elif choice == "2":
                settings()
            else:
                print("Invalid option.")
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as e:
            print("[ERROR]", e)
            input("Press Enter to continue...")


if __name__ == "__main__":
    if os.geteuid() != 0 or len(sys.argv) != 3 or sys.argv[1] not in ("up", "down"):
        sys.exit("Usage (root): fou_manager.py up|down NAME")
    try:
        (up if sys.argv[1] == "up" else down)(sys.argv[2])
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as e:
        print("[ERROR]", e, file=sys.stderr)
        sys.exit(1)
