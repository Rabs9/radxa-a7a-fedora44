#!/usr/bin/env python3
"""real-clocks-dtsi: the CPU operating points of the overclocked device tree, cut to what ran on the board.

  python3 tools/real-clocks-dtsi.py <sun60iw2p1-cpu-vf-overclocked.dtsi>      (rewrites it in place)

Measured on one board (speed bin 26m-vf0400) on 2026-11-27, kernel 6.6.98-a7a.202611270815 with patch 0007:
  A76 (cluster1): 2288 @ 1200 mV, 2392 @ 1300, 2496 @ 1300 (30 min), 2600 @ 1360 (30 min); 2678 @ 1400 failed a
                  30-minute run, 2704 and up failed at up to 1500 mV.
  A55 (cluster0): 2184 @ 1300 mV; 2288 failed at 1300 and at 1340.
The CPU PLLs step in 26 MHz (the crystal) and round down, so an operating point is named after the rate the PLL
really makes: A55 1900 -> 1898, 2000 -> 1976, 2100 -> 2080, 2200 -> 2184; A76 2100 -> 2080, 2200 -> 2184,
2300 -> 2288, 2400 -> 2392, 2500 -> 2496. Points above the measured tops are removed.
Every voltage is put on the PMIC's grid (AXP8191 DCDC3/DCDC5: 10 mV steps to 1200 mV, 20 mV steps from 1220 to
1540): the OPP core drops a point whose voltage the regulator cannot make, so 1250/1350/1450 never ran.
Only the vf0400 column is measured; vf0200 follows it where the table had them equal or vf0200 lower; the other
columns keep their earlier values, on the grid.
Exit 0: rewritten; 1: the file is not laid out as expected (nothing written)."""
import re
import sys

PATH = sys.argv[1]
RENAME = {"cluster0": {1900: 1898, 2000: 1976, 2100: 2080, 2200: 2184},
          "cluster1": {2100: 2080, 2200: 2184, 2300: 2288, 2400: 2392, 2500: 2496}}
TOP = {"cluster0": 2184, "cluster1": 2600}
MEASURED = {"cluster0": {2184: 1300000}, "cluster1": {2288: 1200000, 2392: 1300000, 2496: 1300000, 2600: 1360000}}
UV = re.compile(r"(opp-microvolt-26m-(vf0\d0\d) = <)(\d+)(>;)")


def grid(uv: int) -> int:
    if uv <= 1200000:
        return -(-uv // 10000) * 10000
    return 1200000 + -(-(uv - 1200000) // 20000) * 20000


def main() -> int:
    lines = open(PATH).read().split("\n")
    out, table, i, changes = [], None, 0, []
    while i < len(lines):
        line = lines[i]
        m = re.match(r"\t(cluster[01])_opp_table: ", line)
        if m:
            table = m.group(1)
        elif re.match(r"\t\w+_opp_table: |\t[\w-]+ \{$", line) and table:
            table = None
        comment = re.match(r"\t\t/\* Overclock: A(55|76) @ (\d+)MHz.*\*/$", line)
        start = re.match(r"\t\topp@(\d+)000000 \{$", lines[i + 1] if comment else line) if table else None
        if table and start:
            j = i + (2 if comment else 1)
            while lines[j] != "\t\t};":
                j += 1
            block = lines[i:j + 1]
            mhz = int(start.group(1))
            new = RENAME[table].get(mhz, mhz)
            if new > TOP[table]:
                changes.append(f"{table}: removed {mhz} MHz")
                i = j + 1
                if i < len(lines) and lines[i].strip() == "" and out and out[-1].strip() == "":
                    i += 1
                continue
            text = "\n".join(block)
            if new != mhz:
                text = text.replace(f"opp@{mhz}000000 {{", f"opp@{new}000000 {{")
                text = text.replace(f"<{mhz}000000>", f"<{new}000000>")
                text = re.sub(r"(/\* Overclock: A(?:55|76) @ )\d+MHz", rf"\g<1>{new}MHz", text)
                changes.append(f"{table}: {mhz} -> {new} MHz")
            want = MEASURED[table].get(new)

            def fix(mo):
                col, uv = mo.group(2), int(mo.group(3))
                if uv == 0:
                    return mo.group(0)
                v = uv
                if want and col == "vf0400":
                    v = want
                elif want and col == "vf0200":
                    v = max(want, grid(uv))
                v = grid(v)
                if v != uv:
                    changes.append(f"{table} {new} MHz {col}: {uv // 1000} -> {v // 1000} mV")
                return f"{mo.group(1)}{v}{mo.group(4)}"
            text = UV.sub(fix, text)
            out.extend(text.split("\n"))
            i = j + 1
            continue
        out.append(line)
        i += 1
    s = "\n".join(out)
    for t, top in TOP.items():
        body = s.split(f"{t}_opp_table:")[1].split("_opp_table:")[0]
        rates = [int(r) // 1000000 for r in re.findall(r"opp-hz = /bits/ 64 <(\d+)>", body)]
        if not rates or max(rates) != top:
            print(f"{t}: top operating point {max(rates) if rates else None} MHz, expected {top}: nothing written")
            return 1
        bad = [int(v) for v in re.findall(r"opp-microvolt-26m-vf0\d0\d = <(\d+)>", body) if int(v) and grid(int(v)) != int(v)]
        if bad:
            print(f"{t}: voltages off the grid remain: {sorted(set(bad))}: nothing written")
            return 1
    open(PATH, "w").write(s)
    print("\n".join(changes))
    return 0


if __name__ == "__main__":
    sys.exit(main())
