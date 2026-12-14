#!/usr/bin/env python3
"""standard-dtb: the device tree of the "standard" image, made from the one the kernel package ships.

  tools/standard-dtb.py <kernel's.dtb> <vendor.dtb> <out.dtb>

The kernel packages carry the owner's overclocked device tree: operating points above the vendor's ceiling (CPU to
2184/2600 MHz where the vendor's tables end at 1800/2002, GPU points above 1008 MHz), thermal trip points moved to
suit them, and the owner's fan curve. The standard image runs the same kernels at the vendor's clocks and with the
vendor's cooling. Its device tree is the package's own, proven one with these changes, all taken from a device tree
compiled from the vendor's unmodified sources (tools/standard-dtb.sh makes that reference):
  - every operating point (a node opp@<Hz>) that the vendor's table does not have is removed;
  - `temperature` and `hysteresis` of the thermal trip points are set to the vendor's values;
  - the fan curve's own trip points and cooling maps (nodes fan-<n> of a thermal zone) are removed, the cooling maps
    the vendor has get the vendor's cooling-device (each reference to the same node in this tree), and the fan
    (compatible "pwm-fan") the vendor's cooling-levels: the vendor's fan, one trip at which it ramps to full;
  - the GPU's boot clock (`clk_rate`) is set to the vendor's top GPU operating point (1008 MHz), every rate the GPU
    node pins at probe (`assigned-clock-rates`, the open-stack kernel's) is held to that top, and the minimum of the
    GPU's rail (the regulator its gpu-supply names) is set to the vendor's;
  - the CPU PLL limits of patch 0007 (a7a,cpu-l-max-mhz, a7a,cpu-b-max-mhz) are removed: Allwinner's limits.
Everything else stays as the package has it: the RGMII delay that makes gigabit ethernet work on this board, the
bindings the kernel of that release expects.

The result is checked before it is written: no node may be left that the vendor's tree lacks, every operating point
that remains must be the vendor's property for property, every trip point must have the vendor's limits, and the
removed nodes must not be referred to from anywhere. What still differs from the vendor's tree is printed.
Needs fdtput (package dtc). Exit 0: written; 1: the trees differ in a way this tool does not understand; 2: usage."""

from __future__ import annotations

import re
import shutil
import struct
import subprocess
import sys

OPP = re.compile(r"/opp@\d+$")
TRIP_PROPS = ("temperature", "hysteresis")
PLL_LIMITS = ("a7a,cpu-l-max-mhz", "a7a,cpu-b-max-mhz")
GPU = re.compile(r"/gpu@[0-9a-f]+$")
FAN_CURVE = re.compile(r"^/thermal-zones/[^/]+/(?:trips|cooling-maps)/fan-\d+$")
MAP = re.compile(r"^/thermal-zones/[^/]+/cooling-maps/[^/]+$")
MINUV = "regulator-min-microvolt"


def parse(path: str):
    """{node path: {property: bytes}} of a flattened device tree."""
    with open(path, "rb") as f:
        d = f.read()
    magic, _, off_struct, off_strings = struct.unpack(">IIII", d[:16].ljust(16, b"\0"))
    if magic != 0xD00DFEED:
        raise ValueError(f"{path} is not a device tree blob")
    nodes, stack, p = {}, [], off_struct

    def name_at(o):
        return d[off_strings + o:d.index(b"\0", off_strings + o)].decode()

    while True:
        tok = struct.unpack(">I", d[p:p + 4])[0]
        p += 4
        if tok == 1:
            e = d.index(b"\0", p)
            stack.append(d[p:e].decode())
            p = (e + 4) & ~3
            nodes["/" + "/".join(stack[1:])] = {}
        elif tok == 2:
            stack.pop()
        elif tok == 3:
            ln, no = struct.unpack(">II", d[p:p + 8])
            p += 8
            nodes["/" + "/".join(stack[1:])][name_at(no)] = d[p:p + ln]
            p = (p + ln + 3) & ~3
        elif tok == 9:
            return nodes
        elif tok != 4:
            raise ValueError(f"{path}: unknown token {tok} in the structure block")


def cells(v: bytes):
    return struct.unpack(f">{len(v) // 4}I", v) if v is not None and len(v) % 4 == 0 else None


def by_phandle(nodes, ref):
    """The node a single-phandle property points at, or None."""
    c = cells(ref)
    if not c or len(c) != 1:
        return None
    hits = [n for n, p in nodes.items() if cells(p.get("phandle")) == c]
    return hits[0] if len(hits) == 1 else None


def in_ours(ours, vendor, value: bytes, what: str):
    """The vendor's cooling-device cells (<phandle min max>...) with each phandle made this tree's phandle of the same
    node (each compilation numbers them differently), or ValueError."""
    c = list(cells(value) or ())
    if not c or len(c) % 3:
        raise ValueError(f"{what}: the vendor's cooling-device is not <phandle min max> entries")
    for i in range(0, len(c), 3):
        node = by_phandle(vendor, struct.pack(">I", c[i]))
        if node is None or node not in ours or not cells(ours[node].get("phandle")):
            raise ValueError(f"{what}: the vendor's cooling device {c[i]} is no node of this tree")
        c[i] = cells(ours[node]["phandle"])[0]
    return c


def plan(ours, vendor):
    """(nodes to remove: operating points and the fan curve's own, [(node, property, value or [values])] to set,
    [(node, property)] to delete), or ValueError when the trees differ in a way this tool does not understand."""
    extra = sorted(set(ours) - set(vendor))
    remove = [n for n in extra if (OPP.search(n) and n.rsplit("/", 1)[0] in vendor) or FAN_CURVE.search(n)]
    other = [n for n in extra if n not in remove and not any(n.startswith(r + "/") for r in remove)]
    if other:
        raise ValueError("nodes the vendor's tree does not have and that are no operating points: " + ", ".join(other[:8]))
    missing = sorted(n for n in set(vendor) - set(ours))
    if missing:
        raise ValueError("nodes of the vendor's tree that the kernel's tree lacks: " + ", ".join(missing[:8]))
    for n in remove:
        if ("phandle" in ours[n] or "linux,phandle" in ours[n]) and not FAN_CURVE.search(n):
            raise ValueError(f"{n} is referred to from elsewhere in the tree (it has a phandle): not removed")
    # a fan-curve trip point is referred to by the fan curve's own cooling maps only, which go with it
    gone = {cells(ours[n]["phandle"])[0] for n in remove if cells(ours[n].get("phandle"))}
    for n in sorted(set(ours) - set(remove)):
        if MAP.search(n) and cells(ours[n].get("trip")) and cells(ours[n]["trip"])[0] in gone:
            raise ValueError(f"{n} refers to a fan-curve trip point that is to be removed")
    sets = []
    for n in sorted(set(ours) & set(vendor)):
        if MAP.search(n) and "cooling-device" in vendor[n]:
            if "trip" in vendor[n] and cells(ours[n].get("trip")) != tuple(in_ours(ours, vendor, vendor[n]["trip"] + b"\0" * 8, n)[:1]):
                raise ValueError(f"{n}: its trip point is not the vendor's")
            want = in_ours(ours, vendor, vendor[n]["cooling-device"], n)
            if list(cells(ours[n].get("cooling-device")) or ()) != want:
                sets.append((n, "cooling-device", want))
        if "pwm-fan" in strings(ours[n].get("compatible")) and ours[n].get("cooling-levels") != vendor[n].get("cooling-levels"):
            if not cells(vendor[n].get("cooling-levels")):
                raise ValueError(f"{n}: the vendor's fan has no cooling-levels")
            sets.append((n, "cooling-levels", list(cells(vendor[n]["cooling-levels"]))))
    for n in sorted(set(ours) - set(remove)):
        if n.startswith("/thermal-zones/") and "/trips/" in n:
            for prop in TRIP_PROPS:
                a, b = ours[n].get(prop), vendor[n].get(prop)
                if a != b:
                    if b is None or len(b) != 4:
                        raise ValueError(f"{n}: the vendor's tree has no single-cell {prop}")
                    sets.append((n, prop, cells(b)[0]))
    deletes = [(n, p) for n in sorted(ours) for p in sorted(ours[n]) if p in PLL_LIMITS and p not in vendor.get(n, {})]
    for n in sorted(ours):
        if not GPU.search(n) or n not in vendor:
            continue
        if "clk_rate" in ours[n]:
            gpu_tables = [t for t in tables(vendor) if "gpu" in t.rsplit("/", 1)[-1]]
            if len(gpu_tables) != 1:
                raise ValueError("the vendor's tree has no single GPU operating point table to take the GPU's boot clock from")
            top = ceiling(vendor, gpu_tables[0]) * 1000000
            if cells(ours[n]["clk_rate"]) != (top,):
                sets.append((n, "clk_rate", top))
        rates = cells(ours[n].get("assigned-clock-rates"))
        if rates and any(r > gpu_top(vendor) for r in rates):
            sets.append((n, "assigned-clock-rates", [min(r, gpu_top(vendor)) for r in rates]))
        rail = by_phandle(ours, ours[n].get("gpu-supply"))
        if rail and rail in vendor and ours[rail].get(MINUV) != vendor[rail].get(MINUV):
            b = vendor[rail].get(MINUV)
            if b is None or len(b) != 4:
                raise ValueError(f"{rail}: the vendor's tree has no single-cell {MINUV}")
            sets.append((rail, MINUV, cells(b)[0]))
    return remove, sets, deletes


def gpu_top(vendor):
    """The vendor's top GPU operating point in Hz, or ValueError."""
    gpu_tables = [t for t in tables(vendor) if "gpu" in t.rsplit("/", 1)[-1]]
    if len(gpu_tables) != 1:
        raise ValueError("the vendor's tree has no single GPU operating point table to take the GPU's boot clock from")
    return ceiling(vendor, gpu_tables[0]) * 1000000


def strings(v):
    return v.rstrip(b"\0").decode(errors="replace").split("\0") if v else []


def check(out, vendor):
    """Problems of the finished tree (an empty list is a pass)."""
    bad = [f"node {n} is not in the vendor's tree" for n in sorted(set(out) - set(vendor))]
    for n in sorted(set(out) & set(vendor)):
        try:
            if MAP.search(n) and "cooling-device" in vendor[n] and list(cells(out[n].get("cooling-device")) or ()) != in_ours(out, vendor, vendor[n]["cooling-device"], n):
                bad.append(f"{n}: cooling-device is not the vendor's")
        except ValueError as e:
            bad.append(str(e))
        if "pwm-fan" in strings(out[n].get("compatible")) and out[n].get("cooling-levels") != vendor[n].get("cooling-levels"):
            bad.append(f"{n}: cooling-levels are not the vendor's")
        if GPU.search(n) and cells(out[n].get("assigned-clock-rates")) and max(cells(out[n]["assigned-clock-rates"])) > gpu_top(vendor):
            bad.append(f"{n}: a GPU clock is pinned above the vendor's top operating point")
    for n in sorted(set(out) & set(vendor)):
        if OPP.search(n):
            for prop in sorted(set(out[n]) | set(vendor[n])):
                if prop not in ("phandle", "linux,phandle") and out[n].get(prop) != vendor[n].get(prop):
                    bad.append(f"{n}: {prop} is not the vendor's")
        if n.startswith("/thermal-zones/") and "/trips/" in n:
            for prop in TRIP_PROPS:
                if out[n].get(prop) != vendor[n].get(prop):
                    bad.append(f"{n}: {prop} is not the vendor's")
    for n in sorted(out):
        for prop in PLL_LIMITS:
            if prop in out[n]:
                bad.append(f"{n}: {prop} is still there (the standard image runs Allwinner's CPU PLL limits)")
    return bad


def ceiling(nodes, table: str):
    """The highest opp-hz of an operating point table, in MHz (0 when the table is not there)."""
    top = 0
    for n, props in nodes.items():
        if n.startswith(table + "/") and OPP.search(n) and "opp-hz" in props:
            c = cells(props["opp-hz"])
            top = max(top, (c[0] << 32 | c[1]) // 1000000)
    return top


def tables(nodes):
    return sorted({n.rsplit("/", 1)[0] for n in nodes if OPP.search(n)})


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 3:
        print(__doc__)
        return 2
    src, ref, dst = argv
    if not shutil.which("fdtput"):
        print("standard-dtb: fdtput is not installed (package dtc)")
        return 2
    try:
        ours, vendor = parse(src), parse(ref)
        remove, sets, deletes = plan(ours, vendor)
    except (OSError, ValueError) as e:
        print(f"standard-dtb: {e}")
        return 1
    if not remove and not sets and not deletes:
        print(f"standard-dtb: {src} has the vendor's operating points and trip points already: nothing to make standard")
        return 1
    tmp = dst + ".tmp"
    shutil.copyfile(src, tmp)
    try:
        # labels of removed nodes, when the tree was compiled with them
        symbols = [k for k, v in ours.get("/__symbols__", {}).items() if v.rstrip(b"\0").decode(errors="replace") in remove]
        for k in symbols:
            subprocess.run(["fdtput", "-d", tmp, "/__symbols__", k], check=True)
        for k in range(0, len(remove), 20):
            subprocess.run(["fdtput", "-r", tmp, *remove[k:k + 20]], check=True)
        for node, prop, value in sets:
            subprocess.run(["fdtput", "-t", "u", tmp, node, prop, *[str(v) for v in (value if isinstance(value, list) else [value])]], check=True)
        for node, prop in deletes:
            subprocess.run(["fdtput", "-d", tmp, node, prop], check=True)
        out = parse(tmp)
    except (OSError, ValueError, subprocess.CalledProcessError) as e:
        print(f"standard-dtb: {e}")
        return 1
    bad = check(out, vendor)
    # nothing but the planned changes happened to the tree
    for n in out:
        for prop in set(out[n]) | set(ours[n]):
            if out[n].get(prop) != ours[n].get(prop) and (n, prop) not in {(a, b) for a, b, _ in sets} | set(deletes) and n != "/__symbols__":
                bad.append(f"{n}: {prop} changed although nothing asked for it")
    if set(ours) - set(out) != set(remove):
        bad.append("the nodes that are gone are not exactly the operating points and fan-curve nodes that were to be removed")
    if bad:
        print("standard-dtb: the result is not what was intended:")
        for b in bad[:20]:
            print("  " + b)
        return 1
    shutil.move(tmp, dst)
    fan = [n for n in remove if FAN_CURVE.search(n)]
    print(f"removed {len(remove) - len(fan)} operating points the vendor's tables do not have and {len(fan)} nodes of the fan curve, "
          f"set {len(sets)} values to the vendor's")
    for t in tables(ours):
        print(f"  {t}: ceiling {ceiling(ours, t)} MHz -> {ceiling(out, t)} MHz (vendor {ceiling(vendor, t)})")
    for node, prop, value in sets:
        was = cells(ours[node].get(prop)) or ("none",)
        print(f"  {node}: {prop} {was[0] if len(was) == 1 else ' '.join(map(str, was))} -> {value if not isinstance(value, list) else ' '.join(map(str, value))}")
    for node, prop in deletes:
        print(f"  {node}: {prop} removed (was {cells(ours[node][prop])[0]})")
    left = [(n, p) for n in sorted(set(out) & set(vendor)) for p in sorted(set(out[n]) | set(vendor[n]))
            if p not in ("phandle", "linux,phandle") and out[n].get(p) != vendor[n].get(p)]
    # cells that differ only in small numbers are references to other nodes, numbered differently by each compilation
    left = [(n, p) for n, p in left if not (cells(out[n].get(p)) and cells(vendor[n].get(p)) and len(out[n][p]) == len(vendor[n][p])
                                              and all(a < 4096 and b < 4096 for a, b in zip(cells(out[n][p]), cells(vendor[n][p])) if a != b))]
    print(f"still different from the vendor's tree, as in the kernel's own ({len(left)}): " + "; ".join(f"{n} {p}" for n, p in left[:12]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
