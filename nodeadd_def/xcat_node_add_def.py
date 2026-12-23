#!/usr/bin/env python3
"""Interactive xCAT node definition tool (single and multiple node addition).

Usage: add_nodedef.py [--dry-run] [--no-color]
"""
import argparse
import collections
import glob
import ipaddress
import os
import re
import shutil
import subprocess
import sys

try:
    import readline  # Line editing, history and tab completion
except ImportError:
    readline = None

# ---------------------------------------------------------------- settings ---
BMC_USERNAME = "root"
BMC_PASSWORD = "0penBmc"
POSTSCRIPTS = "confignetwork -s,lustre.sh,ringbuf.sh"
MIN_PREFIX, MAX_PREFIX = 18, 24
MIN_DIGITS = 3
MAX_BATCH = 2000
PLACEHOLDER_MACS = ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff")

Node = collections.namedtuple("Node", "number name mac ip bmc ib")
NETWORKS = (("ip", "Private"), ("bmc", "BMC"), ("ib", "InfiniBand"))


# ---------------------------------------------------------------- terminal ---
class UI:
    color = sys.stdout.isatty() and "NO_COLOR" not in os.environ
    CODES = {"red": "31", "green": "32", "yellow": "33", "cyan": "36", "bold": "1"}

    @classmethod
    def paint(cls, text, style):
        return "\033[%sm%s\033[0m" % (cls.CODES[style], text) if cls.color else text

    @classmethod
    def ok(cls, msg):
        print(cls.paint("[ OK ] ", "green") + msg)

    @classmethod
    def warn(cls, msg):
        print(cls.paint("[WARN] ", "yellow") + msg)

    @classmethod
    def error(cls, msg):
        print(cls.paint("[FAIL] ", "red") + msg)

    @classmethod
    def section(cls, title):
        print("\n" + cls.paint("── %s %s" % (title, "─" * max(3, 66 - len(title))), "cyan"))


BANNER = """
======================================================================
              xCAT NODE DEFINITION TOOL
      Add compute / HM / GPU node definitions (mkdef)
======================================================================
 INPUT FORMATS
   Subnet prefix   18 to 24                     e.g. 22
   Groups          node type(s), comma list     e.g. compute
   Name prefix     text before the number       e.g. rbcn
   Base IP         address belonging to NODE 1  e.g. 10.10.0.1
                   (node 25 then gets 10.10.0.25)
   Nodes           number, range, list or name  e.g. 7
                   1-10        1-4,8,10-12      rbcn007
                   rbcn[001-016]                rbcn001,rbcn005
   MAC file        one MAC per line; LINE N is the MAC of NODE N

 SINGLE NODE      A) MAC-based: IPs are calculated from the base IPs
                  B) IP-based:  you type the Private, BMC and IB IPs
 MAC CONFLICTS    You are asked for a new MAC (Enter skips that node)

 Press Enter to accept a [default]. Ctrl+C returns to the menu.
======================================================================"""


def ask(label, validate=None, default=None, hint=None):
    """Prompt until validate(text) succeeds; return its result."""
    if hint:
        print("  " + hint)
    prompt = "%s%s: " % (label, " [%s]" % default if default else "")
    while True:
        text = input(prompt).strip() or (default or "")
        if not text:
            UI.error("A value is required.")
            continue
        try:
            return validate(text) if validate else text
        except ValueError as exc:
            UI.error(str(exc))


def confirm(question):
    return input(question + " [y/N]: ").strip().lower() in ("y", "yes")


# -------------------------------------------------------------- validators ---
def valid_subnet(text):
    if not re.match(r"^/?\d+$", text):
        raise ValueError("Enter a number such as 22.")
    value = int(text.lstrip("/"))
    if not MIN_PREFIX <= value <= MAX_PREFIX:
        raise ValueError("Subnet prefix must be between %d and %d." % (MIN_PREFIX, MAX_PREFIX))
    return value


def valid_groups(text):
    groups = [g.strip() for g in text.split(",")]
    if not all(re.match(r"^[A-Za-z][\w-]*$", g) for g in groups):
        raise ValueError("Use letters, digits, '_' or '-'; separate groups with commas.")
    return ",".join(groups)


def valid_prefix(text):
    if not re.match(r"^[A-Za-z][A-Za-z0-9-]*$", text):
        raise ValueError("Start with a letter; use only letters, digits and '-'.")
    return text


def valid_ip(text):
    try:
        return str(ipaddress.IPv4Address(text))
    except ValueError:
        raise ValueError("'%s' is not a valid IPv4 address (e.g. 10.10.0.1)." % text)


def valid_mac(text):
    """Accept aa:bb:cc:dd:ee:ff or hyphens, plus xCAT's mac1|mac2!host form."""
    parts = []
    for part in text.strip().split("|"):
        mac, bang, host = part.partition("!")
        if not re.match(r"^[0-9A-Fa-f]{2}([:-])(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2}$", mac):
            raise ValueError("'%s' is not a valid MAC address." % part)
        if mac.lower().replace("-", ":") in PLACEHOLDER_MACS:
            raise ValueError("'%s' is a placeholder, not a real NIC address." % mac)
        parts.append(mac.replace("-", ":") + bang + host)
    return "|".join(parts)


def mac_list(text):
    """Every plain MAC address found in text, lower-cased."""
    found = re.findall(r"(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}", text)
    return [m.lower().replace("-", ":") for m in found]


def read_mac_file(text):
    path = os.path.expanduser(text)
    try:
        with open(path) as handle:
            return path, handle.readlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError("Cannot read MAC file: %s" % exc)


def parse_nodes(text, prefix):
    """Turn '1-4,8', 'cn001,cn005' or 'cn[001-004,009]' into node numbers."""
    text = re.sub(r"\s*-\s*", "-", text)
    bracket = re.escape(prefix) + r"\[([\d,\- ]+)\]"
    text = re.sub(bracket, lambda m: m.group(1), text)
    numbers = set()
    for token in filter(None, re.split(r"[,\s]+", text)):
        pattern = r"^(?:{0})?(\d+)(?:-(?:{0})?(\d+))?$".format(re.escape(prefix))
        match = re.match(pattern, token)
        if not match:
            raise ValueError("Cannot read '%s'. Examples: 5, 1-10, %s001, %s[001-004]"
                             % (token, prefix, prefix))
        first = int(match.group(1))
        last = int(match.group(2) or first)
        if first < 1 or last < first:
            raise ValueError("Invalid range '%s': numbers start at 1 and must ascend." % token)
        if last - first >= MAX_BATCH:
            raise ValueError("Range '%s' is larger than %d nodes." % (token, MAX_BATCH))
        numbers.update(range(first, last + 1))
    if not numbers:
        raise ValueError("No nodes given.")
    if len(numbers) > MAX_BATCH:
        raise ValueError("At most %d nodes per operation." % MAX_BATCH)
    return sorted(numbers)


# ------------------------------------------------------------- node logic ---
def node_name(number, prefix, last_number):
    """Zero-pad to the width of the largest node number, minimum 3 digits."""
    width = max(len(str(last_number)), MIN_DIGITS)
    return "%s%s" % (prefix, str(number).zfill(width))


def node_address(base, number, subnet, label):
    """Original rule: third + n//254, fourth + n%254 - 1."""
    first, second, third, fourth = (int(x) for x in base.split("."))
    third += number // 254
    fourth += number % 254 - 1
    if not (0 <= third <= 255 and 0 <= fourth <= 255):
        raise ValueError("%s IP for node %d would be invalid (%d.%d.%d.%d)."
                         % (label, number, first, second, third, fourth))
    return check_host("%d.%d.%d.%d" % (first, second, third, fourth), subnet, label)


def check_host(text, subnet, label):
    """Rules shared by calculated and manually entered addresses."""
    address = ipaddress.IPv4Address(valid_ip(text))
    network = ipaddress.ip_network("%s/%d" % (address, subnet), strict=False)
    if address in (network.network_address, network.broadcast_address):
        raise ValueError("%s IP %s is the network or broadcast address of /%d."
                         % (label, address, subnet))
    return str(address)


def allocate(cfg, number):
    """Calculate all three addresses for one node number."""
    return {key: node_address(cfg[key], number, cfg["subnet"], label)
            for key, label in NETWORKS}


def claim_ips(name, addresses, taken):
    """Reserve a node's IPs, or raise if any belongs to a different node."""
    claimed = {}
    for value in addresses.values():
        holder = taken.get(value, claimed.get(value))
        if holder is not None and (holder != name or value in claimed):
            raise ValueError("IP %s is already assigned to %s." % (value, holder))
        claimed[value] = name
    taken.update(claimed)


def mac_holder(mac, name, taken):
    """Return (address, node) if part of mac belongs to another node."""
    for value in mac_list(mac):
        if taken.get(value, name) != name:
            return value, taken[value]
    return None


def resolve_mac(name, raw, taken):
    """Prompt until name has a valid, unique MAC. Returns None to skip."""
    raw = raw.strip()
    while True:
        try:
            if not raw:
                raise ValueError("No MAC address was supplied for %s." % name)
            mac = valid_mac(raw)
            clash = mac_holder(mac, name, taken)
        except ValueError as exc:
            found = mac_list(raw)
            clash = mac_holder(raw, name, taken) if found else None
            if not clash:
                print("\n" + UI.paint("[WARNING] MAC address cannot be used!", "yellow"))
                print("Requested For: %s\nReason       : %s" % (name, exc))
        else:
            if not clash:
                for value in mac_list(mac):
                    taken[value] = name
                return mac
        if clash:
            print("\n" + UI.paint("[WARNING] MAC address already assigned!", "yellow"))
            print("\nMAC Address : %s\nAssigned To : %s\nRequested For: %s"
                  % (clash[0], clash[1], name))
        print("\nPlease enter a unique MAC address (Enter to skip %s):" % name)
        raw = input("New MAC Address: ").strip()
        if not raw:
            return None
        try:
            valid_mac(raw)
        except ValueError:
            continue  # the loop reports why
        if not mac_holder(raw, name, taken):
            print(UI.paint("[SUCCESS] MAC address validated.", "green"))
            print(UI.paint("[SUCCESS] Node %s is ready for definition." % name, "green"))


def outside_warnings(cfg, nodes):
    warnings = []
    for key, label in NETWORKS:
        if key not in cfg:
            continue
        net = ipaddress.ip_network("%s/%d" % (cfg[key], cfg["subnet"]), strict=False)
        outside = [n.name for n in nodes if ipaddress.IPv4Address(getattr(n, key)) not in net]
        if outside:
            warnings.append("%d %s IP(s) fall outside %s (first: %s)."
                            % (len(outside), label, net, outside[0]))
    return warnings


# ------------------------------------------------------------------- xCAT ---
def run_command(args):
    """Run a command without a shell; return (success, output or error)."""
    try:
        result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True, errors="replace")
    except OSError as exc:
        return False, str(exc)
    if result.returncode:
        message = (result.stderr or result.stdout).strip()
        return False, message or "exit code %d" % result.returncode
    return True, result.stdout


def load_inventory():
    """Return {node: attribute text} for existing nodes, or None if unavailable."""
    ok, listing = run_command(["lsdef", "-t", "node"])
    if not ok:
        UI.warn("Could not list existing nodes: " + listing)
        return None
    inventory = {line.split()[0]: "" for line in listing.splitlines() if "(node)" in line}
    if inventory:
        ok, details = run_command(["lsdef", "-t", "node", "-i", "ip,bmc,mac,nicips.ib0"])
        if not ok:
            UI.warn("Could not read existing IP/MAC values: " + details)
            return None
        current = None
        for line in details.splitlines():
            if line.startswith("Object name:"):
                current = line.split(":", 1)[1].strip()
            elif current in inventory:
                inventory[current] += line.strip() + "\n"
    return inventory


def find_owners(inventory):
    """Map every IP and MAC already defined in xCAT to its node."""
    owners = {}
    for name, text in inventory.items():
        values = re.findall(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", text)
        for value in values + mac_list(text):
            owners[value] = name
    return owners


def mkdef_args(node, groups):
    return [
        "mkdef", "-f", "-t", "node", node.name,
        "groups=%s,all" % groups,
        "bmc=" + node.bmc, "bmcpassword=" + BMC_PASSWORD, "bmcusername=" + BMC_USERNAME,
        "nicips.ib0=" + node.ib, "nicnetworks.ib0=ib0", "nictypes.ib0=Infiniband",
        "mgt=ipmi", "ip=" + node.ip, "installnic=mac", "primarynic=mac",
        "mac=" + node.mac, "netboot=xnba", "postscripts=" + POSTSCRIPTS,
    ]


# --------------------------------------------------------------- workflow ---
def collect_config(single, last, inventory, owners):
    """Gather one operation's input.

    Returns (cfg, targets, skipped, typed_ips, raw_macs); targets are
    (number, name) pairs and typed_ips is None when IPs are to be calculated.
    """
    def field(key, label, validate):
        default = str(last[key]) if key in last else None
        last[key] = ask(label, validate, default)
        return last[key]

    manual = False
    if single:
        UI.section("Single node method")
        print("  A) MAC-based: enter the MAC, IPs are calculated\n"
              "  B) IP-based:  enter Private, BMC and IB IPs yourself")

        def method(text):
            if text.lower() not in ("a", "b"):
                raise ValueError("Choose A or B.")
            return text.lower() == "b"
        manual = ask("Method", method)

    UI.section("1. Group and naming")
    cfg = {"groups": field("groups", "Node type / group(s)", valid_groups),
           "prefix": field("prefix", "Node name prefix", valid_prefix)}

    UI.section("2. Network")
    cfg["subnet"] = field("subnet", "Subnet prefix (18-24)", valid_subnet)
    if not manual:
        print("  Enter the address for NODE NUMBER 1, even if you are adding other numbers.")
        for key, label in NETWORKS:
            cfg[key] = field(key, label + " base IP", valid_ip)

    UI.section("3. Node" if single else "3. Nodes")

    def select(text):
        numbers = parse_nodes(text, cfg["prefix"])
        if single and len(numbers) != 1:
            raise ValueError("Enter exactly one node (use menu option 2 for more).")
        return numbers

    if not single:
        print("  Examples: 1-10 | 1-4,8 | %s[001-016]" % cfg["prefix"])
    numbers = ask("Node number or name" if single else "Nodes to add", select)
    targets = [(n, node_name(n, cfg["prefix"], numbers[-1])) for n in numbers]

    skipped = []
    existing = [name for _, name in targets if name in inventory]
    if existing:
        UI.warn("Already defined: " + ", ".join(existing))
        print("  Overwriting (mkdef -f) replaces the current definition.")
        if input("Type 'overwrite' to replace, or press Enter to skip: ").strip() != "overwrite":
            skipped = existing
            targets = [t for t in targets if t[1] not in existing]
    if not targets:
        return cfg, targets, skipped, None, {}

    typed = None
    if manual:
        number, name = targets[0]
        typed, taken = {}, dict(owners)
        for key, label in NETWORKS:
            # Offer the calculated address when this session already has a base IP
            suggestion = None
            if key in last:
                try:
                    suggestion = node_address(last[key], number, cfg["subnet"], label)
                except ValueError:
                    pass

            def check(text, key=key, label=label):
                address = check_host(text, cfg["subnet"], label)
                claim_ips(name, dict(typed, **{key: address}),
                          dict(owners))
                return address
            typed[key] = ask(label + " IP", check, suggestion)
            if suggestion and typed[key] != suggestion:
                UI.warn("The allocation rule would give %s." % suggestion)

    raw = {}
    if single:
        entered = input("MAC address (Enter to read it from a MAC file): ").strip()
        if entered:
            raw[targets[0][0]] = entered
    if not raw:
        path, lines = ask("MAC file", read_mac_file, last.get("mac_file"),
                          "Line N = node N. Tab completes file names.")
        last["mac_file"] = path
        raw = {n: lines[n - 1] for n, _ in targets if n <= len(lines)}
    return cfg, targets, skipped, typed, raw


def build_nodes(cfg, targets, typed, raw, owners):
    """Check IPs, then settle MACs. Returns (nodes, failed, skipped)."""
    taken, ready, failed = dict(owners), [], []
    for number, name in targets:
        try:
            addresses = typed or allocate(cfg, number)
            claim_ips(name, addresses, taken)
            ready.append((number, name, addresses))
        except ValueError as exc:
            UI.error("%s: %s" % (name, exc))
            failed.append((name, str(exc)))

    # Reserve the file's usable MACs first, so a replacement typed for one
    # node cannot take the address listed for a later node.
    for number, name, _ in ready:
        try:
            mac = valid_mac(raw.get(number, "").strip())
        except ValueError:
            continue
        if not mac_holder(mac, name, taken):
            for value in mac_list(mac):
                taken[value] = name

    nodes, skipped = [], []
    for number, name, addresses in ready:
        mac = resolve_mac(name, raw.get(number, ""), taken)
        if mac:
            nodes.append(Node(number, name, mac, **addresses))
        else:
            skipped.append(name)
    return nodes, failed, skipped


def preview(cfg, nodes):
    UI.section("Review")
    print("Groups: %s,all   Subnet: /%d   BMC user: %s   BMC password: ********"
          % (cfg["groups"], cfg["subnet"], BMC_USERNAME))
    print("Boot: mgt=ipmi netboot=xnba installnic=mac primarynic=mac ib0=Infiniband")
    print("Postscripts: %s\n" % POSTSCRIPTS)
    width = max([len(n.name) for n in nodes] + [4])
    row = "{:<%d}  {:<15}  {:<15}  {:<15}  {}" % width
    print(UI.paint(row.format("NODE", "PRIVATE IP", "BMC IP", "IB IP", "MAC"), "bold"))
    for n in nodes:
        print(row.format(n.name, n.ip, n.bmc, n.ib, n.mac))


def add_nodes(single, last, dry_run):
    inventory = load_inventory()
    if inventory is None:
        if not dry_run and not confirm("Duplicates cannot be checked, and existing nodes "
                                       "could be overwritten. Continue anyway?"):
            return
        inventory = {}
    owners = find_owners(inventory)
    cfg, targets, skipped, typed, raw = collect_config(single, last, inventory, owners)
    nodes, failed, mac_skipped = build_nodes(cfg, targets, typed, raw, owners)
    skipped += mac_skipped
    warnings = outside_warnings(cfg, nodes)

    added = []
    if nodes:
        preview(cfg, nodes)
        for message in warnings:
            UI.warn(message)
        if failed:
            UI.warn("%d node(s) with errors are NOT included." % len(failed))
        action = "Simulate" if dry_run else "Create"
        if not confirm("\n%s %d node definition(s)?" % (action, len(nodes))):
            UI.warn("Cancelled. Nothing was changed. Your answers are kept as defaults.")
            return
        latest = None if dry_run else load_inventory()
        if latest is not None:
            now = find_owners(latest)
            for node in list(nodes):
                values = [node.ip, node.bmc, node.ib] + mac_list(node.mac)
                if ((node.name in latest and node.name not in inventory)
                        or any(now.get(v, node.name) != node.name for v in values)):
                    nodes.remove(node)
                    failed.append((node.name, "xCAT changed during input; run again."))
        UI.section("Execution")
        try:
            for index, node in enumerate(nodes, 1):
                step = "(%d/%d) %s" % (index, len(nodes), node.name)
                if dry_run:
                    shown = mkdef_args(node, cfg["groups"])
                    shown = ["bmcpassword=********" if a.startswith("bmcpassword=") else a
                             for a in shown]
                    print(step + ": " + " ".join("'%s'" % a if " " in a else a for a in shown))
                    added.append(node.name)
                    continue
                ok, output = run_command(mkdef_args(node, cfg["groups"]))
                if ok:
                    UI.ok(step + " added")
                    added.append(node.name)
                else:
                    UI.error(step + ": " + output)
                    failed.append((node.name, output))
        except KeyboardInterrupt:
            done = set(added) | {name for name, _ in failed}
            unfinished = [n.name for n in nodes if n.name not in done]
            print()
            UI.warn("Interrupted. Check with lsdef: " + ", ".join(unfinished))

    UI.section("Summary (dry run)" if dry_run else "Summary")
    label = "Would add" if dry_run else "Added"
    print(UI.paint("%-10s %d  %s" % (label, len(added), ", ".join(added)), "green"))
    print(UI.paint("%-10s %d  %s" % ("Skipped", len(skipped), ", ".join(skipped)), "yellow"))
    print(UI.paint("%-10s %d" % ("Failed", len(failed)), "red"))
    for name, reason in failed:
        print("    %s: %s" % (name, reason))


def complete_path(text, state):
    matches = glob.glob(os.path.expanduser(text) + "*")
    matches = [m + "/" if os.path.isdir(m) else m for m in matches]
    return matches[state] if state < len(matches) else None


def main():
    parser = argparse.ArgumentParser(description="Add xCAT node definitions interactively.")
    parser.add_argument("--dry-run", action="store_true",
                        help="show the mkdef commands without running them")
    parser.add_argument("--no-color", action="store_true", help="disable colored output")
    args = parser.parse_args()
    if args.no_color:
        UI.color = False
    if readline:
        readline.set_completer_delims(" \t\n")
        readline.set_completer(complete_path)
        readline.parse_and_bind("tab: complete")

    print(UI.paint(BANNER, "cyan"))
    if args.dry_run:
        UI.warn("DRY RUN: no node definitions will be changed.")
    elif not shutil.which("mkdef") or not shutil.which("lsdef"):
        UI.error("mkdef/lsdef not found. Run on the xCAT management node after "
                 "'source /etc/profile.d/xcat.sh', or use --dry-run.")
        return 1

    last = {}
    while True:
        try:
            UI.section("Main menu")
            print("  1) Add a single node\n  2) Add multiple nodes\n"
                  "  3) Show input help\n  q) Quit")
            choice = input("Choose: ").strip().lower()
            if choice in ("1", "2"):
                add_nodes(choice == "1", last, args.dry_run)
            elif choice == "3":
                print(UI.paint(BANNER, "cyan"))
            elif choice in ("q", "quit", "exit"):
                return 0
            else:
                UI.error("Choose 1, 2, 3 or q.")
        except KeyboardInterrupt:
            print()
            UI.warn("Returned to the main menu.")
        except EOFError:
            print()
            return 0


if __name__ == "__main__":
    sys.exit(main())
