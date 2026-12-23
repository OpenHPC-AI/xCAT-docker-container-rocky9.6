# xCAT Node Definition Script

## Overview

[xcat_node_add_def.py](https://github.com/OpenHPC-AI/xCAT-docker-container-rocky9.6/blob/main/nodeadd_def/xcat_node_add_def.py) is an interactive tool that creates xCAT node definitions (`mkdef`) for compute, HM, GPU and other node types. It calculates IP addresses, checks for conflicts and shows a review table before changing anything.

It only creates definitions. It does not run follow-up steps such as `makehosts`, `makedhcp` or `nodeset`.

## Features

- Single-node (MAC-based or IP-based) and multi-node addition
- Automatic Private, BMC and InfiniBand IP allocation
- MAC and IP validation, with duplicate detection against xCAT and the current batch
- Interactive MAC conflict resolution
- Existing nodes are skipped unless you choose to overwrite them
- Dry-run mode, review and confirmation, and a final summary

## Prerequisites

- xCAT management node with `lsdef` and `mkdef` in `PATH`
- Python 3.6 or later (standard library only)
- A user allowed to read and create xCAT objects (typically `root`)
- A MAC file for multi-node addition (optional for single nodes)

## Usage

```bash
source /etc/profile.d/xcat.sh
python3 xcat_node_add_def.py --dry-run    # print the mkdef commands, define nothing
python3 xcat_node_add_def.py              # define nodes
python3 xcat_node_add_def.py --no-color   # plain output
```

| Menu option | Action |
|---|---|
| `1` | Add a single node |
| `2` | Add multiple nodes |
| `3` | Show input help |
| `q` | Quit |

- Press **Enter** to accept a `[default]` remembered from earlier in the session.
- Press **Ctrl+C** at a prompt to return to the menu. Pressing it during execution stops the run; check the unfinished nodes with `lsdef`.
- Press **Tab** to complete MAC file paths (requires `readline`).

## Input Instructions

| Input | Rules | Example |
|---|---|---|
| Groups | Comma-separated; each starts with a letter; letters, digits, `_`, `-`. `all` is added automatically | `compute` |
| Name prefix | Starts with a letter; letters, digits, `-` | `rbcn` |
| Subnet prefix | 18 to 24 | `22` |
| IP address | IPv4; not the network or broadcast address | `10.10.0.1` |

### Node selection and naming

| Form | Example |
|---|---|
| Number or name | `7`, `rbcn007` |
| Range or list | `1-10`, `1-4,8,10-12` |
| Names | `rbcn001,rbcn005` |
| Bracket range | `rbcn[001-016]` |

Numbers start at 1, with up to 2000 nodes per run. Names are zero-padded to at least three digits, or to the width of the largest selected number (`998-1000` gives `rbcn0998` to `rbcn1000`).

### MAC addresses

- Formats: `aa:bb:cc:dd:ee:ff` or `aa-bb-cc-dd-ee-ff` (hyphens are converted to colons)
- xCAT multi-MAC form: `mac1|mac2!hostname`
- `00:00:00:00:00:00` and `ff:ff:ff:ff:ff:ff` are rejected

In the MAC file, **line N belongs to node number N**, even if you are adding only some nodes. For node 25, the MAC must be on line 25. Replacement MACs typed at a prompt are not written back to the file.

### IP allocation

A **base IP** is the address for **node number 1**, not for the first node you select. For node number `N` and base `a.b.c.d`:

```
IP = a.b.(c + N // 254).(d + N % 254 - 1)
```

| Node | Address with base `10.10.0.1` |
|---|---|
| 25 | `10.10.0.25` |
| 253 | `10.10.0.253` |
| 254 | `10.10.1.0` (rejected in a /24) |
| 255 | `10.10.1.1` |

The same rule applies to all three networks, and one subnet prefix is used for all of them. A calculated address outside the base IP's subnet produces a warning.

## Examples

### Add a single node (MAC-based)

```
Choose: 1
Method: A
Node type / group(s): compute
Node name prefix: rbcn
Subnet prefix (18-24): 22
Private base IP: 10.10.0.1
BMC base IP: 10.20.0.1
InfiniBand base IP: 10.30.0.1
Node number or name: 25
MAC address (Enter to read it from a MAC file): aa:bb:cc:dd:ee:25
Create 1 node definition(s)? [y/N]: y
```

Result: `rbcn025` with IPs `10.10.0.25`, `10.20.0.25` and `10.30.0.25`.

### Add a single node (IP-based)

Choose `1`, then method `B`. Enter the group, prefix, subnet and node number, followed by the Private, BMC and InfiniBand IPs. Then type the MAC, or press Enter to read it from a file. If base IPs were entered earlier in the session, calculated addresses are offered as defaults.

### Add multiple nodes

Example `compute_mac.txt` for nodes 1 to 3:

```
aa:bb:cc:dd:ee:01
aa:bb:cc:dd:ee:02
aa:bb:cc:dd:ee:03
```

Choose `2`, enter the group and network details as above, then:

```
Nodes to add: rbcn[001-003]
MAC file: compute_mac.txt
Create 3 node definition(s)? [y/N]: y
```

## Validation and Error Handling

| Message or situation | Resolution |
|---|---|
| `mkdef/lsdef not found` | Run on the management node after sourcing `/etc/profile.d/xcat.sh` |
| `MAC address already assigned!` | Enter a unique MAC, or press Enter to skip the node |
| `MAC address cannot be used!` (missing, invalid or placeholder) | Enter the real NIC MAC, or press Enter to skip |
| `IP ... is already assigned to ...` | IP-based: enter another IP. Calculated: check the base IP and node number; the node is marked failed |
| `... is the network or broadcast address` or `... would be invalid` | Check the base IP, node number and subnet prefix |
| `Already defined: ...` | Press Enter to skip, or type `overwrite` to replace (`mkdef -f`) |
| `Duplicates cannot be checked` | Fix `lsdef` first. Continuing risks duplicates and overwrites |
| `xCAT changed during input; run again.` | Another change conflicts with this node; rerun it |

A failed `mkdef` does not stop the remaining nodes. The summary lists added, skipped and failed nodes. To verify a node:

```bash
lsdef rbcn025
```

## Fixed Settings

These are set in the script: `mgt=ipmi`, `netboot=xnba`, `installnic=mac`, `primarynic=mac`, InfiniBand on `ib0`, and postscripts `confignetwork -s,lustre.sh,ringbuf.sh`.

**Security:** the BMC username and password are constants near the top of the script (`BMC_USERNAME`, `BMC_PASSWORD`). The password is masked on screen but passed on the `mkdef` command line. Restrict access to the script and use a non-default password.
