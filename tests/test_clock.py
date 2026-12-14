"""tools/board/a7a-clock against a fake board: the script's /sys, /proc/device-tree, /boot/extlinux, /etc, /home and
module paths are rewritten to a temporary tree; sudo, tee (standing in for the kernel's answer to a sysfs write),
nmcli, lsmod, modinfo, uname, fdtput, chattr and glmark2 are stubs.

What these cover was found the hard way on 2026-11-16, most of it by a reviewer reading for controls that cannot
work: memory rates that are not round numbers of MHz (`a7a-clock ram 854` and the panel's buttons answered "not
available"); a memory limit left by `profile eco` that silently clamped the next request; the NPU, whose cur_freq is
its module clock and never moves; `a7a-clock gpu abc` writing a clock of 0 into the default boot entry; DSU modules
built for another kernel; a WiFi band switch that left a board off the network; and `a7a-clock check`, the read-only
answer to "does this image run at the clocks it promises"."""

import hashlib
import importlib.machinery
import importlib.util
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

P = Path(__file__).resolve().parent.parent
CLOCK = P / "tools/board/a7a-clock"
RELEASE = "6.6.98-test"

TEE = r'''#!/bin/bash
# the kernel's side of a sysfs write: devfreq clamps a request to max_freq, a "stuck" device ignores it, and the
# NPU's cur_freq (its module clock) does not follow its target
mode=w; [ "$1" = -a ] && { mode=a; shift; }
f=$1; v=$(cat)
if [ $mode = a ]; then printf '%s\n' "$v" >> "$f"; else printf '%s\n' "$v" > "$f"; fi
case "$f" in
  */userspace/set_freq)
    d=${f%/userspace/set_freq}
    [ -e "$d/refuse" ] && exit 1        # the memory driver's -ETIMEDOUT: the write itself fails
    [ -e "$d/stuck" ] && exit 0
    m=$(cat "$d/max_freq" 2>/dev/null || echo 0)
    [ "$m" -gt 0 ] && [ "$v" -gt "$m" ] && v=$m
    echo "$v" > "$d/target_freq"
    case "$d" in *npu) ;; *) echo "$v" > "$d/cur_freq" ;; esac ;;
esac
exit 0
'''

NMCLI = r'''#!/bin/bash
# NetworkManager with one or more saved profiles, kept in $NM_STATE/<uuid>/{name,type,band,active}; a band listed
# in $NM_STATE/no-signal cannot be connected on
S=$NM_STATE; echo "nmcli $*" >> "$S/calls"
args=(); for a in "$@"; do case "$a" in -t|-w|-e) ;; 30|no) ;; *) args+=("$a") ;; esac; done
set -- "${args[@]}"
reach() { ! grep -qxF "$(cat "$S/$1/band")" "$S/no-signal" 2>/dev/null; }
case "$*" in
  "-f UUID,TYPE con show") for d in "$S"/*/; do u=$(basename "$d"); echo "$u:$(cat "$d/type")"; done ;;
  "-f UUID con show --active") for d in "$S"/*/; do [ "$(cat "$d/active")" = 1 ] && basename "$d"; done; true ;;
  "-g 802-11-wireless.band con show "*) cat "$S/${*: -1}/band" ;;
  "-g connection.id con show "*) cat "$S/${*: -1}/name" ;;
  "con modify "*) echo "${5-}" > "$S/$3/band" ;;
  "con up "*) u=$3; if reach "$u"; then echo 1 > "$S/$u/active"; else echo 0 > "$S/$u/active"; exit 4; fi ;;
  "-f DEVICE,TYPE,STATE dev status") st=disconnected; for d in "$S"/*/; do [ "$(cat "$d/active")" = 1 ] && st=connected; done; echo "wlan0:wifi:$st" ;;
  "-g GENERAL.AUTOCONNECT device show wlan0") [ -e "$S/user-disconnected" ] && echo no || echo yes ;;
  "device connect wlan0") for d in "$S"/*/; do u=$(basename "$d"); reach "$u" && { echo 1 > "$d/active"; exit 0; }; done; exit 4 ;;
  *) echo "nmcli stub: unexpected call: $*" >&2; exit 99 ;;
esac
'''


class FakeBoard:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="a7a-clock-test."))
        self.root = self.tmp / "root"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.nm = self.tmp / "nm"
        self.nm.mkdir()
        self.cpu = self.root / "sys/devices/system/cpu/cpufreq"
        # the oc tree's tables since 2026-11-30 (cut to what the board ran; points the PLL really makes)
        for pol, top, opps in (("policy0", 2184000, "416000 1196000 2080000 2184000"),
                               ("policy6", 2600000, "408000 1508000 2392000 2496000 2600000")):
            self.put(self.cpu / pol / "cpuinfo_max_freq", top)
            self.put(self.cpu / pol / "scaling_max_freq", top)
            self.put(self.cpu / pol / "scaling_cur_freq", top)
            self.put(self.cpu / pol / "cpuinfo_cur_freq", top)
            self.put(self.cpu / pol / "scaling_governor", "performance")
            self.put(self.cpu / pol / "scaling_available_governors", "performance schedutil ")
            self.put(self.cpu / pol / "scaling_available_frequencies", opps)
        self.dmc = self.root / "sys/class/devfreq/a020000.dmcfreq"
        self.npu = self.root / "sys/class/devfreq/3600000.npu"
        for node, rates in ((self.dmc, "427200000 854400000 1220571428 2136000000"),
                            (self.npu, "492000000 852000000 1008000000")):
            top = rates.split()[-1]
            self.put(node / "available_frequencies", rates)
            self.put(node / "cur_freq", top)
            self.put(node / "target_freq", top)
            self.put(node / "max_freq", top)
            self.put(node / "governor", "performance")
            (node / "userspace").mkdir()
        self.clk(gpu=1008000000, dsu=780000000)
        self.put(self.root / "sys/class/regulator/regulator.5/name", "axp8191-dcdc4")
        self.put(self.root / "sys/class/regulator/regulator.5/microvolts", 800000)
        dt = self.root / "proc/device-tree/soc@3000000/gpu@1800000"
        dt.mkdir(parents=True)
        (dt / "clk_rate").write_bytes(struct.pack(">I", 1008000000))
        # the oc tree raises the A76 PLL limit (patch 0007), which check reads to tell the trees apart
        pll = self.root / "proc/device-tree/soc@3000000/cpupll_ccu@8870000"
        pll.mkdir(parents=True)
        (pll / "a7a,cpu-b-max-mhz").write_bytes(struct.pack(">I", 2600))
        self.variant("oc", 2136)
        # the CCU's NSI and MBUS registers behind /dev/mem, as every boot starts them (both on the 600 MHz tap)
        self.mem(nsi=0xC3000000, mbus=0x81000000, peri0=0xFF126310, ddr=0xF9005800, ddr_pat=0)
        # the shutdown hook that puts NSI back to 600 before a restart (a7a-board-tools installs it)
        hook = self.root / "usr/lib/systemd/system-shutdown/a7a-nsi-stock"
        self.put(hook, "#!/bin/sh\n")
        hook.chmod(0o755)
        self.ext = self.root / "boot/extlinux/extlinux.conf"
        self.put(self.ext, f"default fedora-{RELEASE}\nlabel fedora-{RELEASE}\n\tlinux /boot/vmlinuz-{RELEASE}\n"
                           f"\tfdtdir /usr/lib/linux-image-{RELEASE}/\n\tappend root=/dev/mmcblk0p3")
        self.put(self.root / f"usr/lib/linux-image-{RELEASE}/allwinner/sun60i-a733-cubie-a7a.dtb", f"tree of {RELEASE}")
        for m in ("dsu_oc", "dsu_dyn"):
            self.put(self.root / f"usr/local/lib/a7a/dsu/{RELEASE}/{m}.ko", "")
        self.stub("sudo", '[ "$1" = -n ] && shift; exec "$@"')
        self.stub("tee", TEE, raw=True)
        self.stub("nmcli", NMCLI, raw=True)
        self.stub("lsmod", 'echo "Module Size Used by"')
        self.stub("modinfo", f'echo "{RELEASE} SMP preempt mod_unload aarch64"')
        self.stub("uname", f'[ "$1" = -r ] && echo {RELEASE} || /usr/bin/uname "$@"')
        for name in ("fdtput", "chattr", "sync", "insmod", "rmmod", "glmark2-es2-wayland"):
            self.stub(name, f'echo "{name} $*" >> "{self.tmp}/calls"; exit 0')
        text = CLOCK.read_text()
        for path in ("/sys/", "/proc/device-tree", "/proc/asound/", "/etc/a7a-image-variant", "/etc/a7a/", "/etc/tuned/", "/boot/extlinux",
                     "/home/radxa/", "/var/lib/a7a/", "/usr/lib/linux-image-", "/usr/lib/modules/", "/usr/local/lib/a7a/",
                     "/usr/local/bin/a7a-gpu-stat", "/usr/local/bin/a7a-ac101-dtb", "/dev/mem", "/dev/mmcblk0", "/usr/lib/systemd/system-shutdown/",
                     "/etc/modprobe.d/", "/run/modprobe.d/", "/usr/lib/modprobe.d/"):
            text = text.replace(path, f"{self.root}{path}")
        # every write of the NSI and MBUS switches, in order: the register after each step (a7a-clock waits 10 ms there)
        text = text.replace("    time.sleep(0.01)\n", f"    open('{self.tmp}/nsi-steps', 'a').write('%08x\\n' % rd(off))\n")
        self.script = self.tmp / "a7a-clock"
        self.script.write_text(text)
        # the GPU state reader a7a-clock json runs, reading the fake board's debugfs
        stat = self.root / "usr/local/bin/a7a-gpu-stat"
        stat.parent.mkdir(parents=True, exist_ok=True)
        stat.write_text((P / "tools/board/a7a-gpu-stat").read_text().replace("/sys/", f"{self.root}/sys/")
                        .replace("/dev/mem", f"{self.root}/dev/mem").replace("/etc/a7a/", f"{self.root}/etc/a7a/")
                        .replace("/dev/mmcblk0", f"{self.root}/dev/mmcblk0"))
        stat.chmod(0o755)

    def put(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{value}\n" if value != "" else "")

    def stub(self, name, body, raw=False):
        f = self.bin / name
        f.write_text(body if raw else f"#!/bin/bash\n{body}\n")
        f.chmod(0o755)

    def clk(self, gpu, dsu):
        self.put(self.root / "sys/kernel/debug/clk/clk_summary",
                 f"    pll-gpu   1 1 0 {gpu} 0 0 50000 Y\n       gpu0   1 1 0 {gpu} 0 0 50000 Y\n"
                 f"    cpu_dsu   1 1 0 {dsu} 0 0 50000 Y")

    MEM_BASE = 0x02002000

    def mem(self, nsi=None, mbus=None, peri0=None, ddr=None, ddr_pat=None):
        """/dev/mem: a sparse file whose CCU page holds PLL_PERI0 (0x020020A0, as the board runs it: 2400 MHz, taps
        800 / 1200 (600, 400) / 480), PLL_DDR (0x02002020: 89 x 24 = 2136 MHz, its pattern register 0x02002028 off) and
        the NSI (0x02002580) and MBUS (0x02002588) registers"""
        f = self.root / "dev/mem"
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "r+b" if f.exists() else "w+b") as fh:
            fh.truncate(self.MEM_BASE + 4096)
            for off, v in ((0x580, nsi), (0x588, mbus), (0x0A0, peri0), (0x020, ddr), (0x028, ddr_pat)):
                if v is not None:
                    fh.seek(self.MEM_BASE + off)
                    fh.write(struct.pack("<I", v))

    def reg(self, off):
        with open(self.root / "dev/mem", "rb") as fh:
            fh.seek(self.MEM_BASE + off)
            return struct.unpack("<I", fh.read(4))[0]

    def variant(self, name, ram):
        self.put(self.root / "etc/a7a-image-variant",
                 f"variant={name}\ncpu=A76 2600 MHz, A55 2184 MHz\nram={ram} MHz\ngpu=1008 MHz\nethernet=RGMII tx-delay 9")

    def tuned(self, profile):
        """the power slider's position, as tuned keeps it"""
        self.put(self.root / "etc/tuned/active_profile", profile)

    def tables(self, top0, top6):
        """a tree whose tables end lower (the standard image: the vendor's 1794/2002)"""
        for pol, top, opps in (("policy0", top0, f"416000 1196000 {top0}"), ("policy6", top6, f"408000 1508000 {top6}")):
            for f in ("cpuinfo_max_freq", "scaling_max_freq", "scaling_cur_freq", "cpuinfo_cur_freq"):
                self.put(self.cpu / pol / f, top)
            self.put(self.cpu / pol / "scaling_available_frequencies", opps)

    def wifi(self, uuid, name, band="", active=1):
        for key, value in (("name", name), ("type", "802-11-wireless"), ("band", band), ("active", active)):
            self.put(self.nm / uuid / key, value)

    def read(self, path):
        return Path(path).read_text().strip()

    def calls(self):
        f = self.tmp / "calls"
        return f.read_text() if f.exists() else ""

    def run(self, *args):
        env = dict(os.environ, PATH=f"{self.bin}:/usr/bin:/bin", NM_STATE=str(self.nm))
        return subprocess.run(["bash", str(self.script), *args], capture_output=True, text=True, env=env)

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.b = FakeBoard()
        self.addCleanup(self.b.close)


class RatesTest(Base):
    def test_memory_rates_are_asked_for_in_mhz_and_set_in_the_devices_hz(self):
        for mhz, hz in ((427, "427200000"), (854, "854400000"), (1220, "1220571428"), (1221, "1220571428"),
                        (2136, "2136000000")):
            with self.subTest(mhz=mhz):
                r = self.b.run("ram", str(mhz))
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(self.b.read(self.b.dmc / "cur_freq"), hz)
                self.assertEqual(self.b.read(self.b.dmc / "governor"), "userspace")
                self.assertIn(f"set to {int(hz) // 1000000} MHz", r.stdout)

    def test_a_rate_the_device_does_not_offer_is_refused_and_nothing_is_written(self):
        for bad in ("2000", "abc", ""):
            with self.subTest(arg=bad):
                r = self.b.run("ram", bad)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("427 854 1220 2136", r.stdout)
                self.assertFalse((self.b.dmc / "userspace/set_freq").exists())
                self.assertEqual(self.b.read(self.b.dmc / "governor"), "performance")

    def test_the_limit_profile_eco_leaves_does_not_clamp_the_next_request(self):
        self.b.put(self.b.dmc / "max_freq", 854400000)
        self.b.put(self.b.dmc / "cur_freq", 854400000)
        r = self.b.run("ram", "2136")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.b.read(self.b.dmc / "cur_freq"), "2136000000")
        self.assertEqual(self.b.read(self.b.dmc / "max_freq"), "2136000000")

    def test_a_device_that_does_not_follow_is_reported_and_fails(self):
        (self.b.dmc / "stuck").write_text("")
        r = self.b.run("ram", "854")
        self.assertEqual(r.returncode, 1)
        self.assertIn("asked for 854 MHz, the device is at 2136 MHz", r.stdout)

    def test_a_rate_the_hardware_refuses_is_a_write_error_and_is_reported(self):
        (self.b.dmc / "refuse").write_text("")
        r = self.b.run("ram", "854")
        self.assertEqual(r.returncode, 1)
        self.assertIn("the device refused 854 MHz (the write failed); it is at 2136 MHz", r.stdout)

    def test_the_npu_is_read_at_its_target_because_its_cur_freq_is_the_module_clock(self):
        r = self.b.run("npu", "492")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("set to 492 MHz", r.stdout)
        self.assertEqual(self.b.read(self.b.npu / "cur_freq"), "1008000000")     # the fake's module clock stays
        self.assertIn("-- NPU: step 492 (runs about 126 MHz)  (steps: 492 852 1008)", self.b.run("status").stdout)

    def test_status_tells_the_real_clock_from_a_pll_that_falls_short(self):
        out = self.b.run("status").stdout
        self.assertIn("policy6: 2600 MHz (real, from the PLL)", out)
        self.assertNotIn("does not make", out)
        self.b.put(self.b.cpu / "policy6/cpuinfo_cur_freq", 2236000)     # Allwinner's old limit: 2600 asked, 2236 made
        self.assertIn("policy6: 2236 MHz real (cpufreq says 2600: the PLL does not make what the table asks)", self.b.run("status").stdout)

    def test_status_shows_memory_rates_in_mhz(self):
        self.assertIn("-- RAM (DMC): 2136 MHz  (available: 427 854 1220 2136)", self.b.run("status").stdout)

    def test_cpu_governor_must_be_one_the_kernel_has(self):
        for bad in ("", "turbo"):
            with self.subTest(arg=bad):
                r = self.b.run("cpu", bad) if bad else self.b.run("cpu")
                self.assertEqual(r.returncode, 1)
                self.assertIn("usage: a7a-clock cpu <performance|schedutil>", r.stdout)
                self.assertEqual(self.b.read(self.b.cpu / "policy6/scaling_governor"), "performance")
        self.assertEqual(self.b.run("cpu", "schedutil").returncode, 0)
        self.assertEqual(self.b.read(self.b.cpu / "policy0/scaling_governor"), "schedutil")

    def test_a_governor_is_a_word_not_a_pattern(self):
        for bad in (".*", "performance schedutil", "perf"):
            with self.subTest(arg=bad):
                self.assertEqual(self.b.run("cpu", bad).returncode, 1)
                self.assertEqual(self.b.read(self.b.cpu / "policy6/scaling_governor"), "performance")

    def test_cpu_caps_are_numbers_or_max(self):
        r = self.b.run("cpumax", "01196", "max")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.b.read(self.b.cpu / "policy0/scaling_max_freq"), "1196000")
        self.assertEqual(self.b.read(self.b.cpu / "policy6/scaling_max_freq"), "2600000")
        for bad in (("abc", "1512"), ("1196",), ("1196", "1e3")):
            with self.subTest(args=bad):
                r = self.b.run("cpumax", *bad)
                self.assertEqual(r.returncode, 1)
                self.assertIn("usage: a7a-clock cpumax", r.stdout)

    def test_a_soak_needs_minutes_before_it_can_say_stable(self):
        for bad in ("0", "abc", "-1"):
            with self.subTest(arg=bad):
                r = self.b.run("soak", bad)
                self.assertEqual(r.returncode, 1)
                self.assertIn("usage: a7a-clock soak", r.stdout)
                self.assertNotIn("STABLE", r.stdout)


class GpuEntryTest(Base):
    def digest(self):
        return hashlib.sha256(self.b.ext.read_bytes()).hexdigest()

    def test_what_is_not_a_clock_or_a_voltage_changes_nothing(self):
        before = self.digest()
        for args in (("abc",), ("0",), ("500",), ("700",), ("1500",), ("1008", "99"), ("1008", "5000"), ("1008", "x")):
            with self.subTest(args=args):
                r = self.b.run("gpu", *args)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertEqual(self.digest(), before)
                self.assertEqual(list((self.b.root / "usr/lib").glob("linux-image-gpu*")), [])

    def test_a_valid_clock_becomes_an_entry_of_the_default_entrys_kernel(self):
        r = self.b.run("gpu", "840")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        text = self.b.ext.read_text()
        self.assertTrue(text.startswith("default g_840_800\n"), text)
        self.assertIn(f"label g_840_800\n\tmenu label Fedora, GPU 840 MHz @ 800 mV\n\tlinux /boot/vmlinuz-{RELEASE}\n", text)
        self.assertIn("append root=/dev/mmcblk0p3", text.split("label g_840_800")[1])
        self.assertIn("clk_rate 840000000", self.b.calls())
        self.assertIn("regulator-min-microvolt 800000", self.b.calls())

    def test_a_clock_between_two_validated_pairs_gets_the_voltage_of_the_higher_pair(self):
        for clk, mv in ((840, 800), (1104, 920), (1152, 920), (1200, 960), (1250, 1040), (1399, 1150)):
            with self.subTest(clk=clk):
                r = self.b.run("gpu", str(clk))
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn(f"label g_{clk}_{mv}\n", self.b.ext.read_text())
                self.assertIn(f"regulator-min-microvolt {mv * 1000}", self.b.calls())

    def test_numbers_are_decimal_whatever_their_leading_zeros(self):
        r = self.b.run("gpu", "01300", "01040")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("label g_1300_1040\n", self.b.ext.read_text())
        self.assertIn("clk_rate 1300000000", self.b.calls())
        self.assertEqual(self.b.run("gpu", "0900").returncode, 0)
        self.assertIn("label g_900_800\n", self.b.ext.read_text())

    def test_a_second_entry_is_made_from_the_tree_the_first_one_was_made_from(self):
        # a system whose own tree is the "-standard" one: the default entry names it
        std = self.b.root / f"usr/lib/linux-image-{RELEASE}-standard"
        self.b.put(std / "allwinner/sun60i-a733-cubie-a7a.dtb", "the standard tree")
        self.b.put(self.b.ext, f"default fedora-{RELEASE}\nlabel fedora-{RELEASE}\n\tlinux /boot/vmlinuz-{RELEASE}\n"
                               f"\tfdtdir {std}/\n\tappend root=/dev/mmcblk0p3")
        for clk in ("840", "864"):      # the second one starts from a default that is the first g_* entry
            r = self.b.run("gpu", clk)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            copied = self.b.root / f"usr/lib/linux-image-gpu{clk}v800/allwinner/sun60i-a733-cubie-a7a.dtb"
            self.assertEqual(copied.read_text().strip(), "the standard tree")
            self.assertEqual((self.b.root / f"usr/lib/linux-image-gpu{clk}v800/base").read_text().strip(), f"{std}/")

    def test_the_base_tree_is_the_default_entrys_kernels_not_the_running_kernels(self):
        # the other flavour booted from the menu: there is no tree for it here, so using it would fail
        self.b.stub("uname", '[ "$1" = -r ] && echo 6.6.98-other || /usr/bin/uname "$@"')
        r = self.b.run("gpu", "840")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        copied = self.b.root / "usr/lib/linux-image-gpu840v800/allwinner/sun60i-a733-cubie-a7a.dtb"
        self.assertEqual(copied.read_text().strip(), f"tree of {RELEASE}")


class DsuTest(Base):
    def test_the_module_of_the_running_kernel_is_loaded_from_the_per_release_place(self):
        r = self.b.run("dsu", "1352")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"insmod {self.b.root}/usr/local/lib/a7a/dsu/{RELEASE}/dsu_oc.ko freq=1352000000 uv=1000000", self.b.calls())

    def test_a_module_for_another_kernel_is_refused_before_a_profile_changes_anything(self):
        self.b.stub("modinfo", 'echo "6.6.98+ SMP preempt mod_unload aarch64"')
        for args in (("profile", "eco"), ("profile", "oc"), ("dsu", "dyn"), ("dsu", "1352")):
            with self.subTest(args=args):
                r = self.b.run(*args)
                self.assertEqual(r.returncode, 1)
                self.assertIn(f"is built for kernel '6.6.98+', this one is {RELEASE}: it cannot load", r.stdout)
                self.assertEqual(self.b.read(self.b.cpu / "policy0/scaling_max_freq"), "2184000")
                self.assertEqual(self.b.read(self.b.dmc / "max_freq"), "2136000000")
                self.assertNotIn("insmod", self.b.calls())
                self.assertNotIn("rmmod", self.b.calls())

    def test_a_dsu_clock_the_table_does_not_reach_is_refused_before_anything_is_unloaded(self):
        for bad in ("0", "99999", "08", "1353", "779"):
            with self.subTest(arg=bad):
                r = self.b.run("dsu", bad)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("from 780 (stock) to 1352", r.stdout)
                self.assertNotIn("insmod", self.b.calls())
                self.assertNotIn("rmmod", self.b.calls())
        self.assertEqual(self.b.run("dsu", "01274").returncode, 0)
        self.assertIn("dsu_oc.ko freq=1274000000 uv=1000000", self.b.calls())

    def test_profile_eco_caps_the_clocks_and_loads_the_dynamic_module(self):
        r = self.b.run("profile", "eco")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.b.read(self.b.cpu / "policy0/scaling_max_freq"), "1196000")
        self.assertEqual(self.b.read(self.b.cpu / "policy6/scaling_max_freq"), "1508000")
        self.assertEqual(self.b.read(self.b.dmc / "max_freq"), "854400000")
        self.assertIn("dsu_dyn.ko", self.b.calls())

    def test_profile_balanced_leaves_the_top_steps_out(self):
        r = self.b.run("profile", "balanced")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.b.read(self.b.cpu / "policy0/scaling_max_freq"), "2080000")
        self.assertEqual(self.b.read(self.b.cpu / "policy6/scaling_max_freq"), "2392000")
        self.assertIn("littles<=2080, bigs<=2392", r.stdout)

    def test_profile_oc_asks_for_the_validated_voltage(self):
        self.assertEqual(self.b.run("profile", "oc").returncode, 0)
        self.assertIn("dsu_oc.ko freq=1352000000 uv=1000000", self.b.calls())

    def test_status_names_the_rung_of_the_dynamic_module(self):
        self.b.stub("lsmod", 'echo "Module Size Used by"; echo "dsu_dyn 20480 0"')
        f = self.b.root / "sys/module/dsu_dyn/parameters/oc_hz"
        for value, shown in ((1352000000, "(module: dsu_dyn + 1352 MHz rung)"), (0, "(module: dsu_dyn)"),
                             (None, "(module: dsu_dyn)"), ("", "(module: dsu_dyn)")):
            with self.subTest(oc_hz=value):
                f.unlink(missing_ok=True)
                if value is not None:
                    self.b.put(f, value)
                r = self.b.run("status")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn(shown, r.stdout)
                self.assertIn("-- USB stick", r.stdout)      # status went on past the L3 line
        # the module gone between lsmod and the read of its parameter: no rung without the module
        self.b.stub("lsmod", 'echo "Module Size Used by"')
        self.b.put(f, 1352000000)
        r = self.b.run("status")
        self.assertIn("(module: none -> stock 780)", r.stdout)
        self.assertNotIn("rung", r.stdout)


class PowerTest(Base):
    """`a7a-clock power`: the three positions of KDE's power slider (tuned runs it)."""

    def test_each_position_sets_the_governor_the_cpu_caps_and_the_memory_ceiling(self):
        # caps as cpufreq reads them back: the table's point at or under the profile's rate (1512 -> 1508);
        # Balanced leaves the top steps out, Performance follows the load up to the A76's top and the A55's 2080
        # (2026-12-05: A76 2600 + A55 2184 did not hold with the whole chip loaded)
        for mode, gov, little, big, ram in (("power-saver", "schedutil", "1196000", "1508000", "854400000"),
                                            ("balanced", "schedutil", "2080000", "2392000", "2136000000"),
                                            ("performance", "schedutil", "2080000", "2496000", "2136000000")):
            with self.subTest(mode=mode):
                # values no position sets: a step that does nothing cannot pass on what the one before left
                for pol in ("policy0", "policy6"):
                    self.b.put(self.b.cpu / pol / "scaling_governor", "ondemand")
                    self.b.put(self.b.cpu / pol / "scaling_max_freq", 1)
                self.b.put(self.b.dmc / "max_freq", 1)
                r = self.b.run("power", mode)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                for pol in ("policy0", "policy6"):
                    self.assertEqual(self.b.read(self.b.cpu / pol / "scaling_governor"), gov)
                self.assertEqual(self.b.read(self.b.cpu / "policy0/scaling_max_freq"), little)
                self.assertEqual(self.b.read(self.b.cpu / "policy6/scaling_max_freq"), big)
                self.assertEqual(self.b.read(self.b.dmc / "max_freq"), ram)

    def test_a_change_of_profile_takes_the_l3_off_its_over_bin_rung(self):
        # on the board 2026-11-17: the dynoc preset, then the slider's Balanced, left the L3 with its 1352 MHz rung
        for loaded, params in (("dsu_dyn", {"oc_hz": 1352000000}), ("dsu_oc", {"freq": 1352000000})):
            with self.subTest(loaded=loaded):
                (self.b.tmp / "calls").unlink(missing_ok=True)
                self.b.stub("lsmod", f'echo "Module Size Used by"; echo "{loaded} 20480 0"')
                for k, v in params.items():
                    self.b.put(self.b.root / f"sys/module/{loaded}/parameters/{k}", v)
                r = self.b.run("power", "balanced")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn(f"rmmod {loaded}", self.b.calls())
                self.assertIn(f"insmod {self.b.root}/usr/local/lib/a7a/dsu/{RELEASE}/dsu_dyn.ko\n", self.b.calls())

    def test_a_plain_dynamic_l3_module_stays_loaded(self):
        self.b.stub("lsmod", 'echo "Module Size Used by"; echo "dsu_dyn 20480 0"')
        for oc_hz in (0, None):    # None: a dsu_dyn built before the parameter existed
            with self.subTest(oc_hz=oc_hz):
                (self.b.tmp / "calls").unlink(missing_ok=True)
                f = self.b.root / "sys/module/dsu_dyn/parameters/oc_hz"
                f.unlink(missing_ok=True)
                if oc_hz is not None:
                    self.b.put(f, oc_hz)
                r = self.b.run("power", "power-saver")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertNotIn("rmmod", self.b.calls())
                self.assertNotIn("insmod", self.b.calls())

    def test_both_l3_modules_at_once_are_replaced_by_the_plain_dynamic_one(self):
        self.b.stub("lsmod", 'echo "Module Size Used by"; echo "dsu_dyn 20480 0"; echo "dsu_oc 16384 0"')
        self.b.put(self.b.root / "sys/module/dsu_dyn/parameters/oc_hz", 0)
        r = self.b.run("power", "balanced")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("rmmod dsu_dyn", self.b.calls())
        self.assertIn("rmmod dsu_oc", self.b.calls())
        self.assertIn(f"insmod {self.b.root}/usr/local/lib/a7a/dsu/{RELEASE}/dsu_dyn.ko\n", self.b.calls())

    def test_a_module_for_another_kernel_leaves_the_l3_stock_and_the_profile_still_switches(self):
        # unlike `profile` and `dsu` (DsuTest): tuned runs this, and the slider must still move the CPU and memory
        self.b.stub("modinfo", 'echo "6.6.98+ SMP preempt mod_unload aarch64"')
        self.b.stub("lsmod", 'echo "Module Size Used by"; echo "dsu_dyn 20480 0"')
        r = self.b.run("power", "power-saver")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.b.read(self.b.cpu / "policy0/scaling_max_freq"), "1196000")
        self.assertIn("rmmod dsu_dyn", self.b.calls())
        self.assertNotIn("insmod", self.b.calls())


class WifiTest(Base):
    U = "11111111-2222-3333-4444-555555555555"

    def test_a_band_that_connects_is_kept(self):
        self.b.wifi(self.U, "home")
        r = self.b.run("wifi", "5")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.b.read(self.b.nm / self.U / "band"), "a")
        self.assertEqual(self.b.read(self.b.nm / self.U / "active"), "1")
        self.assertIn("home: band -> 5", r.stdout)

    def test_a_band_without_signal_is_put_back_and_the_board_stays_on_the_network(self):
        self.b.wifi(self.U, "home", band="")
        (self.b.nm / "no-signal").write_text("bg\n")
        r = self.b.run("wifi", "2.4")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("no connection on 2.4: band put back, reconnected", r.stdout)
        self.assertEqual(self.b.read(self.b.nm / self.U / "band"), "")
        self.assertEqual(self.b.read(self.b.nm / self.U / "active"), "1")

    def test_a_profile_name_is_free_text(self):
        self.b.wifi(self.U, "Wi-Fi [5G]: up*stairs")
        r = self.b.run("wifi", "5")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Wi-Fi [5G]: up*stairs: band -> 5", r.stdout)
        self.assertIn(f"nmcli -w 30 con up {self.U}", (self.b.nm / "calls").read_text())     # it was seen as active

    def test_a_wifi_the_user_switched_off_is_not_connected_by_a_band_change(self):
        self.b.wifi(self.U, "home", active=0)
        (self.b.nm / "user-disconnected").write_text("")
        r = self.b.run("wifi", "5")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.b.read(self.b.nm / self.U / "band"), "a")
        self.assertEqual(self.b.read(self.b.nm / self.U / "active"), "0")
        self.assertNotIn("device connect", (self.b.nm / "calls").read_text())

    def test_a_wifi_that_dropped_is_connected_on_the_band_chosen(self):
        # 2026-11-17: the board was off its WiFi, the panel's 5 GHz button changed the band and nothing else
        self.b.wifi(self.U, "home", active=0)
        r = self.b.run("wifi", "5")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("connected on 5", r.stdout)
        self.assertEqual(self.b.read(self.b.nm / self.U / "band"), "a")
        self.assertEqual(self.b.read(self.b.nm / self.U / "active"), "1")

    def test_a_wifi_that_dropped_and_cannot_connect_on_the_band_gets_its_band_back(self):
        self.b.wifi(self.U, "home", band="", active=0)
        (self.b.nm / "no-signal").write_text("a\n")
        r = self.b.run("wifi", "5")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("no connection on 5: band put back, connected", r.stdout)
        self.assertEqual(self.b.read(self.b.nm / self.U / "band"), "")
        self.assertEqual(self.b.read(self.b.nm / self.U / "active"), "1")

    def test_without_a_saved_profile_there_is_nothing_to_lock(self):
        r = self.b.run("wifi", "5")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no saved wifi connection yet", r.stdout)


class JsonTest(Base):
    # a7a-panel asks this for what only root can read (a7a-gpu-stat: the PowerVR driver's debugfs), every 2 s while
    # it is open. The status file as the DDK writes it on the board (2026-11-17), with a load and a recovery added.
    STATUS = ("Driver Status:   OK\n\nDevice ID: 0:128\nFirmware Status: OK\nServer Errors:   0\nHWR Event Count: 3\n"
              "CRR Event Count: 0\nAPM Event Count: 2084\nGPU Utilisation: 37%\nDM Utilisation:  VM0\n           2D:   0% \n"
              "         GEOM:   12% \n           3D:   35% \n          CDM:   4% \n          RAY:   0% \n        GEOM2:   0% ")
    STATS = "MemoryUsageKMalloc                     1623184\nMemoryUsageAllocGPUMemUMA            346980352\nMemoryUsageAllocGPUMemUMAMax         374538240"

    def test_json_gives_the_gpu_state(self):
        self.b.put(self.b.root / "sys/kernel/debug/pvr/status", self.STATUS)
        self.b.put(self.b.root / "sys/kernel/debug/pvr/driver_stats", self.STATS)
        r = self.b.run("json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(dict(l.split("=") for l in r.stdout.split()),
                         {"ram_mhz": "2136", "nsi_mhz": "600", "mbus_mhz": "600", "nsi_boot": "600", "hwr": "3", "gpu_load": "37", "gpu_geom": "12", "gpu_3d": "35",
                          "gpu_cdm": "4", "gpu_mem_mb": "330"})

    def test_json_without_the_memory_statistics_still_gives_the_load(self):
        self.b.put(self.b.root / "sys/kernel/debug/pvr/status", self.STATUS)
        r = self.b.run("json")
        self.assertIn("gpu_load=37", r.stdout)
        self.assertNotIn("gpu_mem_mb", r.stdout)

    def test_json_without_the_gpu_driver_gives_only_the_bus_clocks(self):
        r = self.b.run("json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), ["ram_mhz=2136", "nsi_mhz=600", "mbus_mhz=600", "nsi_boot=600"])

    def test_json_without_dev_mem_gives_only_the_boot_choice(self):
        (self.b.root / "dev/mem").unlink()
        r = self.b.run("json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), ["nsi_boot=600"])

    def test_json_gives_the_memory_pll_settings_and_nsi_from_every_start(self):
        self.b.mem(nsi=0xC1000001, mbus=0x82000002)          # NSI 1068, MBUS 712: the memory PLL / 2 and / 3
        self.b.put(self.b.root / "etc/a7a/nsi-boot", "800")
        dt = self.b.root / "sys/firmware/devicetree/base/soc@3000000/nsi-controller@2020000"
        dt.mkdir(parents=True)
        (dt / "clock-frequency").write_bytes(struct.pack(">II", 600000000, 800000000))
        r = self.b.run("json")
        self.assertEqual(r.stdout.split(), ["ram_mhz=2136", "nsi_mhz=1068", "mbus_mhz=712", "nsi_boot=800", "nsi_dt=800"])
        # on 6.6, a choice of 800 for the 7.x trees too is said: the panel's 800 button keeps it (review 2026-12-10)
        self.b.put(self.b.root / "etc/a7a/nsi-boot-7x", "800")
        self.assertEqual(self.b.run("json").stdout.split()[-1], "nsi_boot7x=800")
        self.b.put(self.b.root / "etc/a7a/nsi-boot", "600")                    # a 7x file alone is no choice
        self.assertNotIn("nsi_boot7x", self.b.run("json").stdout)

    def test_json_gives_the_l3_clock_now(self):
        # dsu_dyn moves it with the load (1040-1274 MHz within 3 s on the board, 2026-12-10): the panel shows it
        self.assertNotIn("dsu_mhz", self.b.run("json").stdout)                 # no debugfs entry: nothing said
        for name, rate, said in (("cpu_dsu", "1274000000", "dsu_mhz=1274"),     # the vendor's 6.6
                                 ("cpu-dsu", "779999999", "dsu_mhz=780"),       # Linux 7.x's name
                                 ("cpu_dsu", "garbled", None),
                                 ("cpu_dsu", "0", None)):                       # gated: no clock to show
            with self.subTest(name=name, rate=rate):
                shutil.rmtree(self.b.root / "sys/kernel/debug/clk", ignore_errors=True)
                self.b.put(self.b.root / f"sys/kernel/debug/clk/{name}/clk_rate", rate)
                out = self.b.run("json").stdout.split()
                self.assertEqual([l for l in out if l.startswith("dsu_mhz=")], [said] if said else [])
                self.assertIn("nsi_boot=600", out)


    def test_balanced_on_a_tree_whose_tables_end_lower_takes_their_tops(self):
        self.b.tables(1794000, 2002000)
        for args in (("power", "balanced"), ("profile", "balanced")):
            with self.subTest(args=args):
                for pol in ("policy0", "policy6"):
                    self.b.put(self.b.cpu / pol / "scaling_max_freq", 1)
                self.assertEqual(self.b.run(*args).returncode, 0)
                self.assertEqual(self.b.read(self.b.cpu / "policy0/scaling_max_freq"), "1794000")
                self.assertEqual(self.b.read(self.b.cpu / "policy6/scaling_max_freq"), "2002000")


class CheckTest(Base):
    def test_check_passes_on_the_image_as_promised(self):
        r = self.b.run("check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("== summary: 0 fail, 0 warn", r.stdout)
        self.assertIn("A76 (big): operating points up to 2600 MHz", r.stdout)
        self.assertIn("GPU at 1008 MHz @ 800 mV", r.stdout)
        self.assertIn("memory controller: runs at 2136 MHz", r.stdout)
        self.assertIn("dsu_oc.ko is built for this kernel", r.stdout)

    def test_check_names_the_wrong_boot_firmware_for_the_variant(self):
        self.b.variant("standard", 2040)
        r = self.b.run("check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL  memory controller: the boot firmware offers 2136 MHz at most, the image says 2040", r.stdout)

    def test_check_fails_when_the_gpu_is_not_at_its_boot_entrys_clock(self):
        self.b.clk(gpu=600000000, dsu=780000000)
        r = self.b.run("check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL  GPU at 600 MHz", r.stdout)

    def test_check_allows_the_pll_its_step(self):
        (self.b.root / "proc/device-tree/soc@3000000/gpu@1800000/clk_rate").write_bytes(struct.pack(">I", 1300000000))
        self.b.clk(gpu=1296000000, dsu=780000000)
        self.b.put(self.b.ext, self.b.ext.read_text().replace(f"default fedora-{RELEASE}", "default g_1300_1040"))
        r = self.b.run("check")
        self.assertIn("PASS  GPU at 1296 MHz", r.stdout)

    def test_check_warns_about_caps_and_a_lowered_memory_clock_without_failing(self):
        self.b.put(self.b.cpu / "policy0/scaling_max_freq", 1800000)
        self.b.put(self.b.dmc / "cur_freq", 854400000)
        r = self.b.run("check")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("WARN  A55 (little): capped at 1800 MHz", r.stdout)
        self.assertIn("WARN  memory controller: at 854 MHz of 2136", r.stdout)

    def test_check_fails_on_dsu_modules_built_for_another_kernel(self):
        self.b.stub("modinfo", 'echo "6.6.98+ SMP preempt mod_unload aarch64"')
        r = self.b.run("check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("dsu_oc.ko is built for kernel '6.6.98+'", r.stdout)
        self.assertIn("the panel's DSU buttons cannot work", r.stdout)

    def test_check_fails_when_there_is_no_module_for_this_kernel(self):
        shutil.rmtree(self.b.root / "usr/local/lib/a7a")
        r = self.b.run("check")
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"DSU module missing: {self.b.root}/usr/local/lib/a7a/dsu/{RELEASE}/dsu_oc.ko", r.stdout)

    def test_check_passes_on_the_balanced_profile_as_the_image_starts(self):
        self.b.tuned("a7a-balanced")
        self.assertEqual(self.b.run("power", "balanced").returncode, 0)
        for pol in ("policy0", "policy6"):     # the clocks follow the load: a cluster at its cap now
            self.b.put(self.b.cpu / pol / "cpuinfo_cur_freq", self.b.read(self.b.cpu / pol / "scaling_max_freq"))
            self.b.put(self.b.cpu / pol / "scaling_cur_freq", self.b.read(self.b.cpu / pol / "scaling_max_freq"))
        r = self.b.run("check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("== summary: 0 fail, 0 warn", r.stdout)
        self.assertIn("PASS  A55 (little): follows the load up to 2080 MHz, Balanced's limit", r.stdout)
        self.assertIn("PASS  A76 (big): follows the load up to 2392 MHz, Balanced's limit", r.stdout)

    def test_check_credits_a_profile_only_with_its_own_caps(self):
        self.b.tuned("a7a-powersave")
        self.assertEqual(self.b.run("power", "power-saver").returncode, 0)
        r = self.b.run("check")
        self.assertIn("PASS  A76 (big): capped at 1508 MHz by the Power Save profile", r.stdout)
        # the panel's balanced preset after the slider's Power Save: Balanced's caps, not Power Save's
        self.assertEqual(self.b.run("profile", "balanced").returncode, 0)
        r = self.b.run("check")
        self.assertNotIn("by the Power Save profile", r.stdout)
        self.assertIn("WARN  A76 (big): capped at 2392 MHz", r.stdout)

    def test_check_takes_power_saves_memory_clock_for_what_it_is(self):
        # seen on the board 2026-12-02: the slider's Power Save (memory 854 MHz by design) gave a WARN to set it to 2136
        self.b.tuned("a7a-powersave")
        self.assertEqual(self.b.run("power", "power-saver").returncode, 0)
        self.b.put(self.b.dmc / "cur_freq", 854400000)
        r = self.b.run("check")
        self.assertIn("PASS  memory controller: at 854 MHz, the Power Save profile's memory clock", r.stdout)
        self.assertNotIn("WARN  memory controller", r.stdout)
        # anywhere else 854 MHz is still worth a word
        self.b.tuned("a7a-balanced")
        r = self.b.run("check")
        self.assertIn("WARN  memory controller: at 854 MHz of 2136", r.stdout)

    def test_eco_says_the_caps_it_set(self):
        r = self.b.run("profile", "eco")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("profile: eco (littles<=1196, bigs<=1508, RAM 854", r.stdout)   # 1512 is not a table point

    def test_check_without_the_variant_file_compares_with_the_hardware(self):
        (self.b.root / "etc/a7a-image-variant").unlink()
        r = self.b.run("check")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("not a published image", r.stdout)


@unittest.skipUnless(shutil.which("dtc") and shutil.which("fdtput") and shutil.which("fdtget"), "dtc, fdtput and fdtget needed")
class CodecTest(Base):
    """`a7a-clock codec`: the 3.5 mm jack of a board built with the AC101 (2026-11-18), with the real a7a-ac101-dtb and
    fdtput over device trees compiled here in the kernel's shape (tests/test_ac101_dtb.py's), one of the kernel package
    and one copy `a7a-clock gpu` made. The review of that day found writes that failed unnoticed, a GPU copy that
    `ac101b` left with the AC101, and no guard on a board built with the AC101B: each has a test here."""
    CARDS_AC101 = " 0 [allwinnerac101 ]: allwinner-ac101 - allwinner-ac101\n                      allwinner-ac101\n" \
                  " 1 [allwinnerhdmi  ]: allwinner-hdmi - allwinner-hdmi\n                      allwinner-hdmi\n"
    CARDS_AC101B = " 0 [sunxiac101b    ]: sunxi-ac101b - sunxi-ac101b\n                      sunxi-ac101b\n" \
                   " 1 [allwinnerhdmi  ]: allwinner-hdmi - allwinner-hdmi\n                      allwinner-hdmi\n"
    CARDS_HDMI = " 0 [allwinnerhdmi  ]: allwinner-hdmi - allwinner-hdmi\n                      allwinner-hdmi\n"

    def setUp(self):
        super().setUp()
        loader = importlib.machinery.SourceFileLoader("test_ac101_dtb_trees", str(P / "tests/test_ac101_dtb.py"))
        trees = importlib.util.module_from_spec(importlib.util.spec_from_loader("test_ac101_dtb_trees", loader))
        loader.exec_module(trees)
        self.tree_src, self.kernel_values = trees.TREE, trees.KERNEL
        (self.b.bin / "fdtput").unlink()                      # the real one: the tool writes real trees
        tool = self.b.root / "usr/local/bin/a7a-ac101-dtb"
        tool.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(P / "tools/board/a7a-ac101-dtb", tool)
        for name in ("amixer", "systemctl"):
            self.b.stub(name, f'echo "{name} $*" >> "{self.b.tmp}/calls"; exit 0')
        for name in ("dmesg", "journalctl"):                  # this boot's kernel log, as the fake board has it
            self.b.stub(name, f'cat "{self.b.tmp}/klog" 2>/dev/null; exit 0')
        self.package = self.dtb(f"linux-image-{RELEASE}")
        self.gpu_copy = self.dtb("linux-image-gpu1008v800")
        self.original = {p: p.read_bytes() for p in (self.package, self.gpu_copy)}
        self.cards(self.CARDS_HDMI)

    def dtb(self, directory, **values):
        out = self.b.root / "usr/lib" / directory / "allwinner/sun60i-a733-cubie-a7a.dtb"
        out.parent.mkdir(parents=True, exist_ok=True)
        src = self.b.tmp / f"{directory}.dts"
        src.write_text(self.tree_src % dict(self.kernel_values, **values))
        subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(out), str(src)], check=True, capture_output=True)
        return out

    def cards(self, text):
        self.b.put(self.b.root / "proc/asound/cards", text.rstrip("\n"))

    def running(self, codec):
        """The running device tree: the AC101 switched on, or not there."""
        node = self.b.root / "proc/device-tree/soc@3000000/twi@7085000/ac101@1a"
        if codec == "AC101":
            node.mkdir(parents=True, exist_ok=True)
            (node / "status").write_bytes(b"okay\0")
        elif node.exists():
            shutil.rmtree(node)

    def has_ac101(self, path):
        r = subprocess.run(["fdtget", str(path), "/soc@3000000/twi@7085000/ac101@1a", "status"], capture_output=True, text=True)
        return r.returncode == 0 and r.stdout.strip() == "okay"

    def kept(self, path):
        return self.b.root / "var/lib/a7a/codec" / (path.parent.parent.name + ".dtb")

    def test_ac101_gives_every_tree_the_ac101_and_keeps_each_as_it_was(self):
        r = self.b.run("codec", "ac101")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for tree in (self.package, self.gpu_copy):
            self.assertTrue(self.has_ac101(tree), tree)
            self.assertEqual(self.kept(tree).read_bytes(), self.original[tree], tree)
            self.assertFalse(Path(str(tree) + ".a7a-new").exists(), tree)        # written beside, renamed over
        self.assertEqual(self.b.read(self.b.root / "etc/a7a/codec"), "ac101")
        self.assertIn("systemctl enable a7a-codec.service", self.b.calls())
        self.assertIn("REBOOT", r.stdout)
        # a second run changes nothing, and what is kept stays the tree as the package had it
        converted = self.package.read_bytes()
        r = self.b.run("codec", "ac101")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.package.read_bytes(), converted)
        self.assertEqual(self.kept(self.package).read_bytes(), self.original[self.package])

    def test_a_tree_without_the_vendors_codec_node_is_left_alone_and_stops_nothing(self):
        # a 7.3 (mainline) kernel's tree has no AC101B node: the switch failed on it at every boot (a7a-codec.service,
        # 2026-12-06) and never reached the trees after it; it sorts between the package's and the gpu copy, as there
        src = self.b.tmp / "mainline.dts"
        src.write_text("/dts-v1/;\n/ {\n\tsoc@3000000 {\n\t\ttwi@7085000 { compatible = \"allwinner,sun55i-a523-i2c\"; };\n\t};\n};\n")
        mainline = self.b.root / "usr/lib/linux-image-7.3.6-a7a73-t1/allwinner/sun60i-a733-cubie-a7a.dtb"
        mainline.parent.mkdir(parents=True)
        subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(mainline), str(src)], check=True, capture_output=True)
        before = mainline.read_bytes()
        r = self.b.run("codec", "ac101")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for tree in (self.package, self.gpu_copy):
            self.assertTrue(self.has_ac101(tree), tree)
        self.assertEqual(mainline.read_bytes(), before)
        self.assertFalse(self.kept(mainline).exists())
        self.gpu_copy.write_bytes(self.original[self.gpu_copy])          # a copy made later, without the AC101
        self.assertEqual(self.b.run("codec", "reapply-trees").returncode, 0)
        self.assertTrue(self.has_ac101(self.gpu_copy))
        self.assertIn(f"{mainline}: no codec node of the vendor's kernel (another kernel's tree): left as it is", self.b.run("codec", "status").stdout)
        r = self.b.run("codec", "ac101b")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(mainline.read_bytes(), before)
        for tree in (self.package, self.gpu_copy):
            self.assertEqual(tree.read_bytes(), self.original[tree], tree)

    def test_ac101b_puts_every_tree_back(self):
        self.assertEqual(self.b.run("codec", "ac101").returncode, 0)
        r = self.b.run("codec", "ac101b")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for tree in (self.package, self.gpu_copy):
            self.assertEqual(tree.read_bytes(), self.original[tree], tree)
            self.assertFalse(self.kept(tree).exists(), tree)
        self.assertFalse((self.b.root / "etc/a7a/codec").exists())
        self.assertIn("systemctl disable a7a-codec.service", self.b.calls())

    def test_a_gpu_copy_made_after_the_switch_is_put_back_too(self):
        self.assertEqual(self.b.run("codec", "ac101").returncode, 0)
        late = self.b.root / "usr/lib/linux-image-gpu1200v920/allwinner/sun60i-a733-cubie-a7a.dtb"
        late.parent.mkdir(parents=True)
        shutil.copy(self.package, late)                       # what `gpu 1200` copies now: a tree with the AC101
        r = self.b.run("codec", "ac101b")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.has_ac101(late))
        self.assertIn("nothing was kept for it", r.stdout)
        st = subprocess.run(["fdtget", str(late), "/soc@3000000/twi@7085000/ac101b@3e", "status"], capture_output=True, text=True)
        self.assertEqual(st.stdout.strip(), "okay")

    def test_a_tree_the_tool_does_not_know_leaves_every_tree_as_it_was(self):
        self.dtb("linux-image-gpu1008v800", irq_bank="2")           # its AC101B interrupt is not PB2
        unknown = self.gpu_copy.read_bytes()
        r = self.b.run("codec", "ac101")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual(self.package.read_bytes(), self.original[self.package])
        self.assertEqual(self.gpu_copy.read_bytes(), unknown)
        self.assertFalse((self.b.root / "etc/a7a/codec").exists())
        self.assertFalse(self.kept(self.package).exists())

    def test_nothing_is_kept_nothing_changes(self):
        keep = self.b.root / "var/lib/a7a/codec"
        keep.parent.mkdir(parents=True)
        keep.write_text("not a directory")                    # the place of the kept copies cannot be made
        r = self.b.run("codec", "ac101")
        self.assertEqual(r.returncode, 1, r.stdout)
        for tree in (self.package, self.gpu_copy):
            self.assertEqual(tree.read_bytes(), self.original[tree], tree)
        self.assertFalse((self.b.root / "etc/a7a/codec").exists())

    def test_a_tree_that_cannot_be_put_back_keeps_the_choice(self):
        self.assertEqual(self.b.run("codec", "ac101").returncode, 0)
        self.kept(self.package).chmod(0)                      # its kept copy cannot be read
        try:
            r = self.b.run("codec", "ac101b")
        finally:
            self.kept(self.package).chmod(0o644)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertTrue(self.has_ac101(self.package))
        self.assertTrue(self.kept(self.package).exists())                     # still there to try again
        self.assertEqual(self.b.read(self.b.root / "etc/a7a/codec"), "ac101")
        self.assertNotIn("systemctl disable", self.b.calls())

    def test_a_board_whose_ac101b_answers_is_not_switched_without_force(self):
        self.cards(self.CARDS_AC101B)
        r = self.b.run("codec", "ac101")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("built with the AC101B", r.stdout)
        self.assertEqual(self.package.read_bytes(), self.original[self.package])
        r = self.b.run("codec", "ac101", "--force")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertTrue(self.has_ac101(self.package))

    def test_reapply_converts_a_new_tree_refreshes_what_is_kept_and_sets_the_playback_path(self):
        self.assertEqual(self.b.run("codec", "ac101").returncode, 0)
        new = self.dtb("linux-image-6.6.99-test")                   # a kernel package installed after the switch
        new_original = new.read_bytes()
        rebuilt = self.dtb(f"linux-image-{RELEASE}", more_i2c='\t\t\trtc@51 { reg = <0x51>; };')   # the same release again, another tree
        rebuilt_original = rebuilt.read_bytes()
        self.cards(self.CARDS_AC101)
        self.running("AC101")
        r = self.b.run("codec", "reapply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.has_ac101(new))
        self.assertEqual(self.kept(new).read_bytes(), new_original)
        self.assertEqual(self.kept(rebuilt).read_bytes(), rebuilt_original)     # what is kept: the tree it replaced
        mixer = [line for line in self.b.calls().splitlines() if line.startswith("amixer")]
        self.assertEqual(mixer, [f"amixer -q -c allwinnerac101 sset {c}" for c in (
            "HPOUTL Source Mux OMIXL", "HPOUTR Source Mux OMIXR", "OutputL Mixer DACL on", "OutputR Mixer DACR on",
            "HPOUTL on", "HPOUTR on")])

    def test_reapply_trees_does_the_trees_only(self):
        self.assertEqual(self.b.run("codec", "ac101").returncode, 0)
        new = self.dtb("linux-image-6.6.99-test")
        self.cards(self.CARDS_AC101)
        r = self.b.run("codec", "reapply-trees")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.has_ac101(new))
        self.assertNotIn("amixer", self.b.calls())

    def test_reapply_says_so_when_the_ac101_does_not_answer(self):
        self.assertEqual(self.b.run("codec", "ac101", "--force").returncode, 0)
        self.running("AC101")
        self.b.put(self.b.tmp / "klog", "[ 6.5] sunxi:sound-ac101:[ERR]: 1724 ac101_probe(): try read ac101 5 times but failed, ac101 probe failed")
        r = self.b.run("codec", "reapply")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("'a7a-clock codec ac101b'", r.stdout)
        r = self.b.run("codec", "status")
        self.assertIn("built with the AC101B. 'a7a-clock codec ac101b', then reboot", r.stdout)

    def test_reapply_without_the_ac101_card_or_without_the_choice_does_nothing(self):
        self.assertEqual(self.b.run("codec", "ac101").returncode, 0)
        r = self.b.run("codec", "reapply")                           # only the HDMI card: no mixer to set
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("amixer", self.b.calls())
        self.assertEqual(self.b.run("codec", "ac101b").returncode, 0)
        before = self.package.read_bytes()
        self.cards(self.CARDS_AC101)
        r = self.b.run("codec", "reapply")                           # the choice is gone: nothing at all
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.package.read_bytes(), before)
        self.assertNotIn("amixer", self.b.calls())

    def test_status_names_the_codec_of_each_tree_and_points_at_the_switch(self):
        self.b.put(self.b.tmp / "klog", "[    9.3] sunxi:sound-ac101b:[ERR]: 1707 ac101b_probe(): try read ac101b 5 times but failed, ac101b probe failed")
        r = self.b.run("codec", "status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("running device tree describes the AC101B", r.stdout)
        self.assertIn(f"{self.package}: AC101B", r.stdout)
        self.assertIn("the jack has no sound card", r.stdout)
        self.assertIn("'a7a-clock codec ac101', then reboot", r.stdout)
        # switched, not yet rebooted
        self.assertEqual(self.b.run("codec", "ac101").returncode, 0)
        r = self.b.run("codec", "status")
        self.assertIn("REBOOT to apply", r.stdout)
        self.assertNotIn("'a7a-clock codec ac101', then reboot", r.stdout)
        # after the reboot: the running tree has the AC101, its card is there, no hint
        self.running("AC101")
        self.cards(self.CARDS_AC101)
        r = self.b.run("codec", "status")
        self.assertIn("running device tree describes the AC101;", r.stdout)
        self.assertIn(f"{self.gpu_copy}: AC101", r.stdout)
        self.assertIn("  the jack's sound card: allwinner-ac101\n", r.stdout)
        self.assertEqual(r.stdout.count("allwinner-ac101"), 1, r.stdout)    # the card's line names it twice
        self.assertNotIn("then reboot", r.stdout)

    AC101B_FAILED = "[    9.3] sunxi:sound-ac101b:[ERR]: 1707 ac101b_probe(): try read ac101b 5 times but failed, ac101b probe failed"
    AC101_FAILED = "[    6.5] sunxi:sound-ac101:[ERR]: 1724 ac101_probe(): try read ac101 5 times but failed, ac101 probe failed"

    def state(self):
        """`codec state`: the one line a7a-panel reads (2026-11-24: the panel offers the switch)."""
        r = self.b.run("codec", "state")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.count("\n"), 1, r.stdout)
        return r.stdout.strip()

    def test_state_on_a_board_built_with_the_ac101_asks_for_the_switch_then_the_restart(self):
        self.b.put(self.b.tmp / "klog", self.AC101B_FAILED)
        self.assertEqual(self.state(), "switch AC101")
        self.assertEqual(self.b.run("codec", "ac101").returncode, 0)
        self.assertEqual(self.state(), "reboot AC101")
        # restarted: the AC101 in the running tree, its card up
        self.running("AC101")
        self.cards(self.CARDS_AC101)
        self.b.put(self.b.tmp / "klog", "")
        self.assertEqual(self.state(), "ok AC101")
        # switched back, not yet restarted, the AC101's card still up: a restart would silence a jack that works
        # (review 2026-11-24: the panel urged that restart): `keep AC101`, whose button switches to it again
        self.assertEqual(self.b.run("codec", "ac101b").returncode, 0)
        self.assertEqual(self.state(), "keep AC101")
        self.assertEqual(self.b.run("codec", "ac101").returncode, 0)
        self.assertEqual(self.state(), "ok AC101")

    def test_state_asks_for_the_restart_only_once_every_tree_has_the_switch(self):
        # the choice made, but a tree a kernel update brought did not take the AC101 (review 2026-11-24: "restart"
        # at every boot, forever): the switch is offered again, and its button says why it stops
        self.b.put(self.b.tmp / "klog", self.AC101B_FAILED)
        self.assertEqual(self.b.run("codec", "ac101").returncode, 0)
        self.assertEqual(self.state(), "reboot AC101")
        self.package.write_bytes(self.original[self.package])
        self.assertEqual(self.state(), "switch AC101")

    def test_state_on_a_board_built_with_the_ac101b_switched_by_force(self):
        # its card up, the trees switched to the AC101: keep the AC101B (its button puts the trees back)
        self.cards(self.CARDS_AC101B)
        self.assertEqual(self.b.run("codec", "ac101", "--force").returncode, 0)
        self.assertEqual(self.state(), "keep AC101B")
        self.assertEqual(self.b.run("codec", "ac101b").returncode, 0)
        self.assertEqual(self.state(), "ok AC101B")

    def test_state_on_a_board_built_with_the_ac101b_is_ok_whatever_the_log_says(self):
        self.cards(self.CARDS_AC101B)
        self.b.put(self.b.tmp / "klog", self.AC101_FAILED)
        self.assertEqual(self.state(), "ok AC101B")

    def test_state_after_a_switch_on_a_board_built_with_the_ac101b_asks_for_the_way_back(self):
        self.assertEqual(self.b.run("codec", "ac101", "--force").returncode, 0)
        self.running("AC101")
        self.b.put(self.b.tmp / "klog", self.AC101_FAILED)
        self.assertEqual(self.state(), "switch AC101B")

    def test_state_without_a_card_or_a_word_in_the_log_is_none(self):
        self.assertEqual(self.state(), "none")
        self.b.put(self.b.tmp / "klog", "[    9.3] some other line")
        self.assertEqual(self.state(), "none")

    def test_state_reads_the_log_through_sudo_only_without_a_password(self):
        # the user cannot read the kernel's journal; sudo works only as `sudo -n` (the panel has no terminal)
        tmp = self.b.tmp
        self.b.stub("journalctl", "exit 0")
        self.b.stub("sudo", f'[ "$1" = -n ] || {{ echo "sudo without -n: $*" >> "{tmp}/calls"; exit 1; }}; shift; '
                            f'[ "$1" = journalctl ] && {{ cat "{tmp}/klog"; exit 0; }}; exec "$@"')
        self.b.put(tmp / "klog", self.AC101B_FAILED)
        self.assertEqual(self.state(), "switch AC101")
        self.assertNotIn("sudo without -n", self.b.calls())
        # sudo refused too: no hint, no wait
        self.b.stub("sudo", "exit 1")
        self.assertEqual(self.state(), "none")

    def test_an_unknown_word_is_refused(self):
        r = self.b.run("codec", "ac102")
        self.assertEqual(r.returncode, 1)
        self.assertIn("usage: a7a-clock codec", r.stdout)



class NsiTest(Base):
    """`a7a-clock nsi` and `mbus` by hand: the chip's main interconnect on PLL_PERI0's 600 (the vendor's) or 800 MHz
    tap, or the memory PLL / 2 (1068, --force), and the memory bus, until the next restart (2026-12-05: the GPU about
    7 % and the NPU about 6 % faster at NSI 800, 30 minutes of CPU + GPU load clean; 1068 hung the board; switched by the
    power profile at boot, it stopped the USB controller on every boot)."""
    N600, N800 = 0xC3000000, 0xC2000000
    STOCK = P / "tools/board/a7a-nsi-stock"

    def src_div(self):
        v = self.b.reg(0x580)
        return (v >> 24) & 7, v & 31

    def steps(self):
        f = self.b.tmp / "nsi-steps"
        out = f.read_text().split() if f.exists() else []
        f.unlink(missing_ok=True)
        return [int(x, 16) for x in out]

    def test_800_and_back_and_nothing_is_kept(self):
        r = self.b.run("nsi", "800", "--force")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("NSI (interconnect) -> 800 MHz until the next restart", r.stdout)
        self.assertIn("If the WiFi or USB devices stop answering, restart the board", r.stdout)
        self.assertEqual(self.src_div(), (2, 0))
        self.assertTrue(self.b.reg(0x580) & 0x80000000, "the gate bit stays")
        self.assertFalse((self.b.root / "etc/a7a/nsi").exists())
        r = self.b.run("nsi", "600", "--force")
        self.assertIn("NSI (interconnect) -> 600 MHz, the vendor's", r.stdout)
        self.assertEqual(self.src_div(), (3, 0))

    def test_each_step_of_a_switch_stays_at_or_under_the_target(self):
        mhz = lambda v: {2: 800, 3: 600}[(v >> 24) & 7] // ((v & 31) + 1)
        for start, target, order in ((self.N600, "800", [0xCB000003, 0xCA000003, 0xCA000000]),
                                     (self.N800, "600", [0xCA000003, 0xCB000003, 0xCB000000])):
            with self.subTest(target=target):
                self.b.mem(nsi=start)
                self.steps()
                self.assertEqual(self.b.run("nsi", target, "--force").returncode, 0)
                got = self.steps()
                self.assertEqual(got, order)
                self.assertTrue(all(mhz(v) <= int(target) for v in got), [hex(v) for v in got])
        r = self.b.run("nsi", "600")                                  # already there: nothing written, no --force
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("NSI (interconnect) already at 600 MHz: nothing switched", r.stdout)
        self.assertEqual(self.steps(), [])

    def test_no_profile_touches_it(self):
        # applied by the power profile at boot (tuned), the switch stopped the USB controller on every boot
        for args in (("power", "performance"), ("power", "balanced"), ("power", "power-saver"), ("profile", "eco"),
                     ("profile", "oc"), ("profile", "dynoc")):
            for start in (self.N600, self.N800):
                with self.subTest(args=args, start=hex(start)):
                    self.b.mem(nsi=start)
                    self.steps()
                    r = self.b.run(*args)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertEqual(self.b.reg(0x580), start)
                    self.assertEqual(self.steps(), [])
                    self.assertNotIn("NSI", r.stdout)

    def test_a_switch_cut_short_is_finished(self):
        for half, target, want in ((0xCA000003, "800", [0xCA000000]), (0xCB000003, "800", [0xCB000003, 0xCA000003, 0xCA000000]),
                                   (0xCA000003, "600", [0xCA000003, 0xCB000003, 0xCB000000])):
            with self.subTest(half=hex(half), target=target):
                self.b.mem(nsi=half)
                self.assertIn("a switch cut short: 'a7a-clock nsi 600 --force' finishes it", self.b.run("nsi", "status").stdout)
                self.assertIn("WARN  NSI at 200 MHz: a switch was cut short" if half == 0xCA000003 else "WARN  NSI at 150 MHz",
                              self.b.run("check").stdout)
                self.steps()
                self.assertEqual(self.b.run("nsi", target, "--force").returncode, 0)
                self.assertEqual(self.steps(), want)

    def test_a_state_it_does_not_know_is_left_alone(self):
        for v in (0xC1000002, 0xC3000005):     # the memory PLL / 3 (no setting of the tool's), 600 / 6 (mainline)
            with self.subTest(v=hex(v)):
                self.b.mem(nsi=v)
                r = self.b.run("nsi", "800", "--force")
                self.assertEqual(r.returncode, 1)
                self.assertIn(f"NSI (interconnect) not touched: the register ({v:08x}) is in a state this tool does not change", r.stdout)
                self.assertEqual(self.b.reg(0x580), v)
                self.assertIn(f"WARN  NSI: the register ({v:08x}) is in a state this tool does not change", self.b.run("check").stdout)

    def test_no_switch_when_the_pll_taps_are_not_800_and_600(self):
        self.b.mem(nsi=self.N600, peri0=0xFF136310)        # the 800 tap's divider moved: /4 = 600
        r = self.b.run("nsi", "800", "--force")
        self.assertEqual(r.returncode, 1)
        self.assertIn("PLL_PERI0's taps are not the 800, 600, 480 and 400 MHz", r.stdout)
        self.assertEqual(self.b.reg(0x580), self.N600)

    def test_only_its_settings(self):
        for bad in ("700", "900", "abc", "stock"):
            with self.subTest(bad=bad):
                r = self.b.run("nsi", bad)
                self.assertEqual(r.returncode, 1)
                self.assertIn("usage: a7a-clock nsi 600|800|1068 [--force]|boot 600|800 [--7x]|status", r.stdout)
                self.assertEqual(self.b.reg(0x580), self.N600)
                r = self.b.run("mbus", bad)
                self.assertEqual(r.returncode, 1)
                self.assertIn("usage: a7a-clock mbus 400|480|600|712|1068 [--force]|status", r.stdout)
                self.assertEqual(self.b.reg(0x588), 0x81000000)

    def test_1068_only_with_force_through_the_memory_pll_and_back(self):
        r = self.b.run("nsi", "1068")
        self.assertEqual(r.returncode, 1)
        self.assertIn("NSI (interconnect) not touched: 1068 MHz is past the tested limit: on 2026-12-05 the board hung", r.stdout)
        self.assertIn("'a7a-clock nsi 1068 --force' sets it anyway", r.stdout)
        self.assertEqual(self.b.reg(0x580), self.N600)
        self.assertEqual(self.steps(), [])
        r = self.b.run("nsi", "1068", "--force")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("NSI (interconnect) -> 1068 MHz until the next restart, past the tested limit", r.stdout)
        self.assertIn("unplug the power", r.stdout)
        self.assertEqual(self.steps(), [0xCB000003, 0xC9000003, 0xC9000001])     # 150, the memory PLL / 4 = 534, / 2
        self.assertIn("NSI (interconnect) 1068 MHz, by hand until the next restart: past the tested limit", self.b.run("nsi", "status").stdout)
        self.assertIn("WARN  NSI at 1068 MHz, by hand: past the tested limit", self.b.run("check").stdout)
        r = self.b.run("nsi", "600", "--force")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.steps(), [0xC9000003, 0xCB000003, 0xCB000000])

    def test_the_memory_pll_settings_need_its_2136(self):
        for kw in (dict(ddr=0xF9005900), dict(ddr_pat=0x80000000)):     # 90 x 24 = 2160; its pattern (a fraction) on
            with self.subTest(**kw):
                self.b.mem(nsi=self.N600, mbus=0x81000000, ddr=0xF9005800, ddr_pat=0)
                self.b.mem(**kw)
                for args in (("nsi", "1068", "--force"), ("mbus", "712", "--force")):
                    r = self.b.run(*args)
                    self.assertEqual(r.returncode, 1, r.stdout)
                    self.assertIn("comes from the memory PLL, which does not run at the 2136 MHz", r.stdout)
                self.assertEqual((self.b.reg(0x580), self.b.reg(0x588)), (self.N600, 0x81000000))
                self.assertEqual(self.b.run("nsi", "800", "--force").returncode, 0)   # the PLL_PERI0 taps still switch
                self.assertEqual(self.b.run("nsi", "600", "--force").returncode, 0)

    def test_mbus_each_setting_and_back(self):
        mhz = lambda v: {1: 600, 2: 2136, 3: 480, 4: 400}[(v >> 24) & 7] // ((v & 31) + 1)
        for want, extra, order, words in (
                ("480", (), [0x89000003, 0x8B000003, 0x8B000000], "480 MHz, by hand until the next restart"),
                ("400", (), [0x89000003, 0x8C000003, 0x8C000000], "400 MHz, by hand until the next restart"),
                ("712", ("--force",), [0x89000003, 0x8A000003, 0x8A000002], "712 MHz, by hand until the next restart: past the tested limit"),
                ("1068", ("--force",), [0x89000003, 0x8A000003, 0x8A000001], "1068 MHz, by hand until the next restart: past the tested limit")):
            with self.subTest(want=want):
                self.b.mem(mbus=0x81000000)
                self.steps()
                r = self.b.run("mbus", want, *extra)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn(f"MBUS (memory bus) -> {want} MHz until the next restart", r.stdout)
                got = self.steps()
                self.assertEqual(got, order)
                self.assertTrue(all(mhz(v) <= int(want) for v in got), [hex(v) for v in got])
                self.assertEqual(self.b.reg(0x580), self.N600)                     # NSI as it was
                self.assertIn(f"MBUS (memory bus) {words}", self.b.run("mbus", "status").stdout)
                self.assertIn(f"WARN  MBUS (memory bus) at {want} MHz, by hand", self.b.run("check").stdout)
                r = self.b.run("mbus", "600")
                self.assertIn("MBUS (memory bus) -> 600 MHz, the vendor's", r.stdout)
                self.assertEqual(self.b.reg(0x588) & ~0x08000000, 0x81000000)

    def test_mbus_past_600_from_the_memory_pll_only_with_force(self):
        for want in ("712", "1068"):
            with self.subTest(want=want):
                r = self.b.run("mbus", want)
                self.assertEqual(r.returncode, 1)
                self.assertIn(f"MBUS (memory bus) not touched: {want} MHz is past the tested limit: ", r.stdout)
                self.assertIn({"712": "held 5 minutes", "1068": "hung the moment it was switched"}[want], r.stdout)
                self.assertEqual(self.b.reg(0x588), 0x81000000)
                self.assertEqual(self.steps(), [])

    def test_a_live_nsi_switch_needs_force(self):
        # switched while the board runs it dropped the WiFi until a restart, twice (2026-12-05, 12-06)
        for target in ("800", "600"):
            with self.subTest(target=target):
                self.b.mem(nsi=self.N800 if target == "600" else self.N600)
                start = self.b.reg(0x580)
                self.steps()
                r = self.b.run("nsi", target)
                self.assertEqual(r.returncode, 1)
                self.assertIn("NSI (interconnect) not touched: switched while the board runs, it drops the WiFi until the next restart", r.stdout)
                self.assertIn(f"'a7a-clock nsi boot {target}' sets it from the next start", r.stdout)
                self.assertIn(f"'a7a-clock nsi {target} --force' switches it now anyway", r.stdout)
                self.assertEqual(self.b.reg(0x580), start)
                self.assertEqual(self.steps(), [])
        self.assertEqual(self.b.run("mbus", "480").returncode, 0)                 # MBUS live: no --force (WiFi stayed)

    def test_the_way_back_after_the_memory_pll_moved(self):
        # the way back to the 600 tap is safe whatever the memory PLL runs at; only a target from it needs its 2136
        self.b.mem(nsi=0xC1000001, mbus=0x82000002, ddr=0xF9005900)          # 1068 / 712 set, then the PLL at 2160
        self.assertIn("nsi_mhz=1080", self.b.run("json").stdout)
        self.steps()
        r = self.b.run("nsi", "600", "--force")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.steps(), [0xC9000003, 0xCB000003, 0xCB000000])
        r = self.b.run("mbus", "600")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.steps(), [0x8A000003, 0x89000003, 0x89000000])
        self.assertEqual(self.b.run("mbus", "712", "--force").returncode, 1)   # but not there again

    def test_a_move_between_two_settings_off_the_vendors_never_runs_above_the_faster(self):
        rate = {(0x580, 1): 2136, (0x580, 2): 800, (0x580, 3): 600, (0x588, 1): 600, (0x588, 2): 2136, (0x588, 3): 480, (0x588, 4): 400}
        for off, start, args, order, top in (
                (0x588, 0x82000002, ("mbus", "400"), [0x8A000003, 0x8C000003, 0x8C000000], 712),
                (0x588, 0x82000001, ("mbus", "712", "--force"), [0x8A000002], 1068),
                (0x580, 0xC1000001, ("nsi", "800", "--force"), [0xC9000003, 0xCA000003, 0xCA000000], 1068)):
            with self.subTest(args=args):
                self.b.mem(**{"nsi" if off == 0x580 else "mbus": start})
                self.steps()
                self.assertEqual(self.b.run(*args).returncode, 0)
                got = self.steps()
                self.assertEqual(got, order)
                self.assertTrue(all(rate[(off, (v >> 24) & 7)] // ((v & 31) + 1) <= top for v in got), [hex(v) for v in got])
                self.b.mem(nsi=self.N600, mbus=0x81000000)

    def test_mbus_away_from_600_needs_the_shutdown_hook(self):
        (self.b.root / "usr/lib/systemd/system-shutdown/a7a-nsi-stock").unlink()
        r = self.b.run("mbus", "480")
        self.assertEqual(r.returncode, 1)
        self.assertIn("a7a-nsi-stock is missing", r.stdout)
        self.assertEqual(self.b.reg(0x588), 0x81000000)
        self.b.mem(mbus=0x8B000000)
        self.assertIn("FAIL  MBUS at 480 MHz without", self.b.run("check").stdout)
        self.assertEqual(self.b.run("mbus", "600").returncode, 0)                 # back to the vendor's: always

    def test_status_and_check_say_where_it_is(self):
        self.assertIn("NSI (interconnect) 600 MHz, the vendor's · MBUS (memory bus) 600 MHz, the vendor's",
                      self.b.run("nsi", "status").stdout)
        self.assertEqual(self.b.run("nsi", "status").stdout, self.b.run("mbus", "status").stdout)
        self.assertIn("-- Interconnect: NSI (interconnect) 600 MHz", self.b.run("status").stdout)
        r = self.b.run("check")
        self.assertIn("PASS  NSI at 600 MHz, the vendor's", r.stdout)
        self.assertIn("PASS  MBUS (memory bus) at 600 MHz, the vendor's", r.stdout)
        self.assertIn("== summary: 0 fail, 0 warn", r.stdout)
        self.b.mem(nsi=self.N800)
        self.assertIn("800 MHz, by hand until the next restart", self.b.run("nsi", "status").stdout)
        self.assertIn("PASS  NSI at 800 MHz, set by hand until the next restart", self.b.run("check").stdout)

    def test_check_credits_performances_little_cap(self):
        self.b.tuned("a7a-performance")
        self.assertEqual(self.b.run("power", "performance").returncode, 0)
        r = self.b.run("check")
        self.assertIn("PASS  A55 (little): follows the load up to 2080 MHz, Performance's limit", r.stdout)
        self.assertNotIn("WARN  A55", r.stdout)
        # and the A76 at 2496: its 2600 top crashed programs under the local model's load (2026-12-06)
        self.assertIn("PASS  A76 (big): follows the load up to 2496 MHz, Performance's limit", r.stdout)
        self.assertNotIn("WARN  A76", r.stdout)

    def stock(self, verb="reboot"):
        """the hook as systemd-shutdown runs it (one verb as its argument), on the fake board's /dev/mem, every write
        recorded like a7a-clock's steps"""
        text = self.STOCK.read_text().replace('"/dev/mem"', f'"{self.b.root}/dev/mem"')
        text = text.replace("            time.sleep(0.01)\n", f"            open('{self.b.tmp}/nsi-steps', 'a').write('%08x\\n' % rd(off))\n")
        f = self.b.tmp / "a7a-nsi-stock"
        f.write_text(text)
        return subprocess.run(["python3", "-I", str(f), verb], capture_output=True, text=True)

    def test_the_shutdown_hook_puts_600_back_before_a_restart(self):
        # a warm restart with NSI at 800 hung before the boot firmware printed a line (2026-12-05)
        for start, order in ((self.N800, [0xCA000003, 0xCB000003, 0xCB000000]), (0xCA000003, [0xCA000003, 0xCB000003, 0xCB000000]),
                             (0xCB000003, [0xCB000000]), (self.N600, []),
                             (0xC1000001, [0xC9000003, 0xCB000003, 0xCB000000]), (0xC1000003, [0xC9000003, 0xCB000003, 0xCB000000])):
            for verb in ("reboot", "poweroff", "halt", "kexec"):
                with self.subTest(start=hex(start), verb=verb):
                    self.b.mem(nsi=start)
                    self.steps()
                    r = self.stock(verb)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(self.steps(), order)
                    self.assertEqual(self.b.reg(0x580) & ~0x08000000, self.N600)
        # states it does not know: left as they are (the gate off, a field it does not set, other sources)
        for left in (0xC1000002, 0xC3000005, 0x42000000, 0xC2000100, 0xC0000000):
            with self.subTest(left=hex(left)):
                self.b.mem(nsi=left)
                self.assertEqual(self.stock().returncode, 0)
                self.assertEqual(self.b.reg(0x580), left)
        self.b.mem(nsi=self.N800, peri0=0xFF136310)  # the taps are not 800 / 600: not touched
        self.stock()
        self.assertEqual(self.b.reg(0x580), self.N800)
        (self.b.root / "dev/mem").unlink()           # nothing to open: still exit 0, nothing must stop a restart
        r = self.stock()
        self.assertEqual(r.returncode, 0)
        self.assertIn("a7a-nsi-stock: NSI and MBUS left as they were", r.stderr)

    def test_the_shutdown_hook_puts_the_memory_bus_back_too(self):
        for start, order in ((0x8B000000, [0x8B000003, 0x89000003, 0x89000000]), (0x8C000000, [0x8C000003, 0x89000003, 0x89000000]),
                             (0x82000002, [0x8A000003, 0x89000003, 0x89000000]), (0x82000001, [0x8A000003, 0x89000003, 0x89000000]),
                             (0x81000003, [0x89000000]), (0x81000000, [])):
            with self.subTest(start=hex(start)):
                self.b.mem(nsi=self.N600, mbus=start)
                self.steps()
                self.assertEqual(self.stock().returncode, 0)
                self.assertEqual(self.steps(), order)
                self.assertEqual(self.b.reg(0x588) & ~0x08000000, 0x81000000)
        self.b.mem(nsi=self.N800, mbus=0x8B000000)                     # both: NSI first, then MBUS
        self.steps()
        self.stock()
        self.assertEqual(self.steps(), [0xCA000003, 0xCB000003, 0xCB000000, 0x8B000003, 0x89000003, 0x89000000])
        for left in (0x02000000, 0x81000002, 0x85000000, 0xC1000000):   # the gate off, 600 / 3, the NPU PLL, a bit not its
            with self.subTest(left=hex(left)):
                self.b.mem(nsi=self.N600, mbus=left)
                self.stock()
                self.assertEqual(self.b.reg(0x588), left)

    def test_800_needs_the_shutdown_hook(self):
        (self.b.root / "usr/lib/systemd/system-shutdown/a7a-nsi-stock").unlink()
        r = self.b.run("nsi", "800", "--force")
        self.assertEqual(r.returncode, 1)
        self.assertIn("a7a-nsi-stock is missing", r.stdout)
        self.assertEqual(self.b.reg(0x580), self.N600)
        self.b.mem(nsi=self.N800)
        self.assertIn("FAIL  NSI at 800 MHz without", self.b.run("check").stdout)

    def test_a_state_with_other_bits_set_is_left_alone(self):
        for v in (0x42000000, 0xC2000100):          # the gate off; a bit the vendor's boot does not set
            with self.subTest(v=hex(v)):
                self.b.mem(nsi=v)
                self.assertEqual(self.b.run("nsi", "600", "--force").returncode, 1)
                self.assertEqual(self.b.reg(0x580), v)

    def test_status_without_dev_mem_names_no_bus_clock(self):
        (self.b.root / "dev/mem").unlink()
        r = self.b.run("nsi", "status")
        self.assertIn("NSI: the register cannot be read", r.stdout)
        self.assertNotIn("MBUS", r.stdout)


@unittest.skipUnless(shutil.which("dtc") and shutil.which("fdtput") and shutil.which("fdtget"), "dtc, fdtput and fdtget needed")
class NsiBootTest(Base):
    """`a7a-clock nsi boot 800|600`: NSI from every start, set by the vendor's NSI driver from the device tree at 0.36 s,
    before USB and WiFi (2026-12-06: 10 minutes of CPU + GPU load with SSD and WiFi traffic clean, where the same switch
    made 25 s into the boot stopped the USB controller). Real trees compiled here: the kernel package's, a copy `gpu`
    made, one the codec switch keeps, and a 7.3 tree without the NSI node."""
    NODE = "/soc@3000000/nsi-controller@2020000"
    TREE = """/dts-v1/;
/ {
	#address-cells = <2>;
	#size-cells = <2>;
	soc@3000000 {
		#address-cells = <2>;
		#size-cells = <2>;
		ccu: clock-controller@2002000 {
			reg = <0x0 0x02002000 0x0 0x1000>;
			#clock-cells = <1>;
		};
		nsi-controller@2020000 {
			compatible = "allwinner,sunxi-nsi-v2";
			reg = <0x0 0x02020000 0x0 0x10000>;
			clocks = <&ccu 1>, <&ccu 53>, <&ccu 51>, <&ccu %(tap)d>, <&ccu 48>, <&ccu 52>, <&ccu 6>, <&ccu 138>;
			clock-names = "pll", "bus", "nsi", "nsi-p", "gic", "nsi-cfg", "bus-p", "cpu_direct";
			clock-frequency = <600000000>, <%(rate)d>;
		};
	};
};
"""
    NO_NSI = "/dts-v1/;\n/ {\n\tsoc@3000000 {\n\t\tgpu@1800000 { clocks = <1 2>; };\n\t};\n};\n"

    def setUp(self):
        super().setUp()
        (self.b.bin / "fdtput").unlink()                      # the real one: the tool writes real trees
        self.b.stub("systemctl", f'echo "systemctl $*" >> "{self.b.tmp}/calls"; exit 0')
        self.package = self.dtb(f"usr/lib/linux-image-{RELEASE}/allwinner/sun60i-a733-cubie-a7a.dtb")
        self.gpu_copy = self.dtb("usr/lib/linux-image-gpu1008v800/allwinner/sun60i-a733-cubie-a7a.dtb")
        self.kept = self.dtb(f"var/lib/a7a/codec/linux-image-{RELEASE}.dtb")
        self.mainline = self.dtb("usr/lib/linux-image-7.3.6-a7a73-t7/allwinner/sun60i-a733-cubie-a7a.dtb", src=self.NO_NSI)
        self.trees = (self.package, self.gpu_copy, self.kept)
        self.original = {t: t.read_bytes() for t in self.trees + (self.mainline,)}
        self.running(600)

    def dtb(self, rel, tap=6, rate=600000000, src=None):
        out = self.b.root / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        dts = self.b.tmp / (out.parent.parent.name + out.name + ".dts")
        dts.write_text(src if src is not None else self.TREE % dict(tap=tap, rate=rate))
        subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(out), str(dts)], check=True, capture_output=True)
        return out

    def running(self, rate):
        """the running device tree's NSI node, as the kernel shows it"""
        d = self.b.root / "sys/firmware/devicetree/base/soc@3000000/nsi-controller@2020000"
        d.mkdir(parents=True, exist_ok=True)
        (d / "clock-frequency").write_bytes(struct.pack(">II", 600000000, rate * 1000000))

    def nsi(self, tree):
        get = lambda prop: subprocess.run(["fdtget", "-t", "u", str(tree), self.NODE, prop], capture_output=True, text=True).stdout.split()
        return get("clocks")[7], get("clock-frequency")

    def test_boot_800_sets_every_tree_with_the_node_and_keeps_the_choice(self):
        r = self.b.run("nsi", "boot", "800")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for tree in self.trees:
            self.assertEqual(self.nsi(tree), ("4", ["600000000", "800000000"]), tree)  # the 800 tap, 800 MHz
            self.assertFalse(Path(str(tree) + ".a7a-new").exists(), tree)
            a = subprocess.run(["dtc", "-q", "-I", "dtb", "-O", "dts", str(tree)], capture_output=True, text=True).stdout
            self.assertEqual(a.count("<0x00 0x2faf0800>") + a.count("0x2faf0800"), 1, tree)   # one rate changed, nothing else
        self.assertEqual(self.mainline.read_bytes(), self.original[self.mainline])   # no NSI node: as it was
        self.assertEqual(self.b.read(self.b.root / "etc/a7a/nsi-boot"), "800")
        self.assertIn("systemctl enable a7a-nsi.service", self.b.calls())
        self.assertIn("REBOOT to apply", r.stdout)
        self.assertIn("unplug the power", r.stdout)
        self.assertEqual(self.b.reg(0x580), 0xC3000000)                        # nothing switched now
        changed = {t: t.read_bytes() for t in self.trees}
        self.assertEqual(self.b.run("nsi", "boot", "800").returncode, 0)        # a second run changes nothing
        self.assertEqual({t: t.read_bytes() for t in self.trees}, changed)

    def test_boot_600_puts_every_tree_back(self):
        self.assertEqual(self.b.run("nsi", "boot", "800").returncode, 0)
        r = self.b.run("nsi", "boot", "600")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for tree in self.trees + (self.mainline,):
            self.assertEqual(tree.read_bytes(), self.original[tree], tree)
        self.assertFalse((self.b.root / "etc/a7a/nsi-boot").exists())
        self.assertIn("systemctl disable a7a-nsi.service", self.b.calls())

    def test_boot_800_needs_the_shutdown_hook(self):
        (self.b.root / "usr/lib/systemd/system-shutdown/a7a-nsi-stock").unlink()
        r = self.b.run("nsi", "boot", "800")
        self.assertEqual(r.returncode, 1)
        self.assertIn("a7a-nsi-stock is missing", r.stdout)
        for tree in self.trees:
            self.assertEqual(tree.read_bytes(), self.original[tree])

    def test_a_tree_the_tool_does_not_know_leaves_every_tree_as_it_was(self):
        odd = self.dtb("usr/lib/linux-image-gpu1200v920/allwinner/sun60i-a733-cubie-a7a.dtb", tap=5)   # pll-de-3x
        r = self.b.run("nsi", "boot", "800")
        self.assertEqual(r.returncode, 1)
        self.assertIn("NSI's node is not one this tool knows", r.stdout)
        self.assertIn("nothing was changed", r.stdout)
        for tree in self.trees:
            self.assertEqual(tree.read_bytes(), self.original[tree], tree)
        self.assertFalse((self.b.root / "etc/a7a/nsi-boot").exists())
        self.assertEqual(self.nsi(odd)[0], "5")

    def test_reapply_gives_a_new_tree_the_choice_and_does_nothing_without_it(self):
        self.assertEqual(self.b.run("nsi", "reapply").returncode, 0)            # no choice: nothing
        self.assertEqual(self.package.read_bytes(), self.original[self.package])
        self.assertEqual(self.b.run("nsi", "boot", "800").returncode, 0)
        new = self.dtb("usr/lib/linux-image-6.6.98-a7a.202612100000/allwinner/sun60i-a733-cubie-a7a.dtb")
        self.assertEqual(self.b.run("nsi", "reapply").returncode, 0)
        self.assertEqual(self.nsi(new), ("4", ["600000000", "800000000"]))
        # --partial: a tree it cannot set does not stop the others
        odd = self.dtb("usr/lib/linux-image-gpu1200v920/allwinner/sun60i-a733-cubie-a7a.dtb", tap=5)
        new2 = self.dtb("usr/lib/linux-image-6.6.98-a7a.202612110000/allwinner/sun60i-a733-cubie-a7a.dtb")
        r = self.b.run("nsi", "reapply")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.nsi(new2), ("4", ["600000000", "800000000"]))
        self.assertEqual(self.nsi(odd)[0], "5")

    def test_status_and_check_follow_the_choice_and_the_running_tree(self):
        self.assertEqual(self.b.run("nsi", "boot", "800").returncode, 0)
        self.assertIn("; every start: 800 from the next one (REBOOT to apply)", self.b.run("nsi", "status").stdout)
        self.assertIn("WARN  NSI at every start: 800 chosen, the running device tree starts it at 600: REBOOT to apply",
                      self.b.run("check").stdout)
        self.running(800)                                                       # restarted: the kernel set 800
        self.b.mem(nsi=0xC2000000)
        out = self.b.run("nsi", "status").stdout
        self.assertIn("NSI (interconnect) 800 MHz, set by the kernel at every start", out)
        self.assertNotIn("REBOOT", out)
        r = self.b.run("check")
        self.assertIn("PASS  NSI at 800 MHz, set by the kernel at every start", r.stdout)
        self.assertIn("== summary: 0 fail, 0 warn", r.stdout)
        # by hand to 600 under that tree: until the next restart
        r = self.b.run("nsi", "600", "--force")
        self.assertIn("NSI (interconnect) -> 600 MHz until the next restart (every start: 800 MHz", r.stdout)
        self.assertIn("600 MHz, by hand until the next restart (this start's device tree set 800)", self.b.run("nsi", "status").stdout)
        r = self.b.run("nsi", "800", "--force")
        self.assertIn("NSI (interconnect) -> 800 MHz until the next restart (every start: 800 MHz", r.stdout)
        # a tree that lost the setting (a kernel installed with the service off) is named
        self.dtb("usr/lib/linux-image-6.6.98-a7a.202612100000/allwinner/sun60i-a733-cubie-a7a.dtb")
        self.assertIn("WARN  NSI at every start: not as chosen in: linux-image-6.6.98-a7a.202612100000 (600, chosen 800) ('a7a-clock nsi boot 800' sets every tree)", self.b.run("check").stdout)

    def test_boot_800_is_refused_when_no_tree_of_the_board_has_the_node(self):
        self.package.unlink()
        self.gpu_copy.unlink()                                  # left: the 7.3 tree, and the copy the codec switch keeps
        r = self.b.run("nsi", "boot", "800")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no device tree of the board has an NSI setting this tool switches", r.stdout)
        self.assertIn("nothing was changed", r.stdout)
        self.assertEqual(self.kept.read_bytes(), self.original[self.kept])
        self.assertFalse((self.b.root / "etc/a7a/nsi-boot").exists())
        self.assertNotIn("systemctl enable", self.b.calls())

    def test_a_default_entry_whose_tree_has_no_node_is_named(self):
        t73 = self.mainline.parent.parent
        self.b.put(self.b.ext, f"default t73\nlabel t73\n\tlinux /boot/vmlinuz-7.3.6\n\tfdtdir {t73}/\n\tappend root=/dev/mmcblk0p3")
        r = self.b.run("nsi", "boot", "800")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn(f"The default boot entry's tree ({self.mainline}) has no NSI setting this tool switches", r.stdout)
        self.assertIn("WARN  NSI at every start: 800 chosen, but the default boot entry's tree has no NSI setting this tool switches", self.b.run("check").stdout)
        # booted from it: the running tree has no NSI node either
        shutil.rmtree(self.b.root / "sys/firmware/devicetree/base/soc@3000000/nsi-controller@2020000")
        self.assertIn("every start: 800 chosen, but this kernel's device tree has no NSI setting this tool switches", self.b.run("nsi", "status").stdout)

    def test_boot_800_on_a_start_that_already_has_it_asks_for_no_restart(self):
        self.running(800)
        r = self.b.run("nsi", "boot", "800")
        self.assertIn("This start already has it.", r.stdout)
        self.assertNotIn("REBOOT", r.stdout)

    def test_only_600_or_800_at_every_start(self):
        for bad in ("1068", "", "700"):
            with self.subTest(bad=bad):
                r = self.b.run("nsi", "boot", *([bad] if bad else []))
                self.assertEqual(r.returncode, 1)
                self.assertIn("usage: a7a-clock nsi boot 600|800 [--7x]", r.stdout)
        for tree in self.trees:
            self.assertEqual(tree.read_bytes(), self.original[tree])


class NsiBootMainlineTest(NsiBootTest):
    """`nsi boot` on Linux 7.x trees: no vendor NSI node; the CCU node's own assigned clocks set NSI at probe (the 7.3
    patches 9008 and 9026). Only a tree that names NSI's source (t13 on: its 800 MHz tap is a fixed clock) switches; a
    t12 tree, whose tap could be retuned under NSI, is left alone."""
    ML = """/dts-v1/;
/ {
	#address-cells = <2>;
	#size-cells = <2>;
	soc {
		#address-cells = <2>;
		#size-cells = <2>;
		ccu: clock-controller@2002000 {
			compatible = "allwinner,sun60i-a733-ccu";
			reg = <0x0 0x02002000 0x0 0x1000>;
			#clock-cells = <1>;
			assigned-clocks = <&ccu 276>, <&ccu 35>;
			assigned-clock-rates = <%(rate)d>, <90316800>;
			%(parents)s
		};
	};
};
"""
    CCU = "/soc/clock-controller@2002000"
    # the trees and helpers of NsiBootTest, not its tests a second time
    locals().update({n: None for n in dir(NsiBootTest) if n.startswith("test_")})

    def ml(self, rel, rate=600000000, parents="assigned-clock-parents = <&ccu 7>, <0>;"):
        return self.dtb(rel, src=self.ML % dict(rate=rate, parents=parents))

    def get(self, tree, prop):
        return subprocess.run(["fdtget", "-t", "u", str(tree), self.CCU, prop], capture_output=True, text=True).stdout.split()

    def dts(self, tree):
        return subprocess.run(["dtc", "-q", "-I", "dtb", "-O", "dts", str(tree)], capture_output=True, text=True).stdout

    def test_boot_800_sets_a_t13_tree_and_leaves_a_t12_tree_alone(self):
        t13 = self.ml("usr/lib/linux-image-7.3.6-a7a73-t13-oc/allwinner/sun60i-a733-cubie-a7a.dtb")
        t12 = self.ml("usr/lib/linux-image-7.3.6-a7a73-t12-oc/allwinner/sun60i-a733-cubie-a7a.dtb", parents="")
        before13, before12 = self.dts(t13), t12.read_bytes()
        # without --7x the 7.x trees keep 600: 800 never ran on 7.3 (review 2026-12-10)
        r = self.b.run("nsi", "boot", "800")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.dts(t13), before13)
        self.assertIn("the Linux 7.x trees stay at 600", r.stdout)
        self.assertEqual(self.b.run("nsi", "reapply").returncode, 0)                        # the service neither
        self.assertEqual(self.dts(t13), before13)
        r = self.b.run("nsi", "boot", "800", "--7x")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.b.read(self.b.root / "etc/a7a/nsi-boot-7x"), "800")
        ph = self.get(t13, "phandle")[0]
        self.assertEqual(self.get(t13, "assigned-clock-rates"), ["800000000", "90316800"])
        self.assertEqual(self.get(t13, "assigned-clock-parents"), [ph, "5", "0"])           # the fixed 800 MHz tap
        changed = [l for l in difflib_lines(before13, self.dts(t13))]
        self.assertEqual(sorted(l[1:].split("=")[0].strip() for l in changed),
                         ["assigned-clock-parents", "assigned-clock-parents", "assigned-clock-rates", "assigned-clock-rates"])
        self.assertEqual(t12.read_bytes(), before12)                                          # no source named: as it was
        self.assertIn(f"{t13}: NSI 800", r.stdout)
        r = self.b.run("nsi", "boot", "600")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.dts(t13), before13)
        self.assertEqual(t12.read_bytes(), before12)
        self.assertFalse((self.b.root / "etc/a7a/nsi-boot-7x").exists())

    def test_a_t12_tree_alone_is_no_tree_to_set(self):
        for t in self.trees:
            t.unlink()
        self.ml(f"usr/lib/linux-image-{RELEASE}/allwinner/sun60i-a733-cubie-a7a.dtb", parents="")
        r = self.b.run("nsi", "boot", "800", "--7x")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no device tree of the board has an NSI setting this tool switches", r.stdout)

    def test_a_7x_tree_with_sources_this_tool_did_not_write_is_never_written(self):
        # skipped by every command, named each time; it blocks neither --7x, nor the service, nor the way back to 600
        # (reviews 2026-12-10)
        odd = self.ml("usr/lib/linux-image-7.3.6-a7a73-t13/allwinner/sun60i-a733-cubie-a7a.dtb",
                      parents="assigned-clock-parents = <&ccu 7>, <&ccu 9>;")
        t13 = self.ml(self.T13)
        before = odd.read_bytes()
        for args in (("800", "--7x"), ("800",), ("600",)):
            with self.subTest(args=args):
                r = self.b.run("nsi", "boot", *args)
                self.assertEqual(r.returncode, 0, r.stdout)
                self.assertIn(f"{odd}: NSI's setting is not one this tool knows: left as it is", r.stdout)
                self.assertEqual(odd.read_bytes(), before)
        self.assertEqual(self.b.run("nsi", "boot", "800", "--7x").returncode, 0)
        self.assertEqual(self.get(t13, "assigned-clock-rates"), ["800000000", "90316800"])   # the others are set
        self.ml(self.T13)                                                                     # a new kernel's tree
        r = self.b.run("nsi", "reapply")
        self.assertEqual(r.returncode, 0, r.stdout)                                           # the service: no failure
        self.assertEqual(self.get(t13, "assigned-clock-rates"), ["800000000", "90316800"])
        self.assertEqual(odd.read_bytes(), before)
        out = self.b.run("check").stdout
        self.assertNotIn("not as chosen", out)
        self.assertIn("a Linux 7.x tree whose NSI setting this tool does not know (left as it is): linux-image-7.3.6-a7a73-t13", out)

    def test_only_unknown_7x_trees_and_plain_800_promise_nothing_for_them(self):
        for t in self.trees:
            t.unlink()
        self.dtb("usr/lib/linux-image-6.6.98-a7a.202612100000/allwinner/sun60i-a733-cubie-a7a.dtb")
        self.ml("usr/lib/linux-image-7.3.6-a7a73-t13/allwinner/sun60i-a733-cubie-a7a.dtb",
                parents="assigned-clock-parents = <&ccu 7>, <&ccu 9>;")
        r = self.b.run("nsi", "boot", "800")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertNotIn("stay at 600", r.stdout)

    def test_status_reads_nsi_from_a_running_7x_tree(self):
        shutil.rmtree(self.b.root / "sys/firmware/devicetree/base/soc@3000000")
        b = self.b.root / "sys/firmware/devicetree/base/soc/clock-controller@2002000"
        b.mkdir(parents=True)
        (b / "assigned-clocks").write_bytes(struct.pack(">4I", 8, 276, 8, 35))
        (b / "assigned-clock-rates").write_bytes(struct.pack(">2I", 800000000, 90316800))
        (b / "assigned-clock-parents").write_bytes(struct.pack(">3I", 8, 5, 0))
        self.b.put(self.b.root / "etc/a7a/nsi-boot", 800)
        self.b.put(self.b.root / "etc/a7a/nsi-boot-7x", 800)
        self.b.stub("uname", '[ "$1" = -r ] && echo 7.3.6-test || /usr/bin/uname "$@"')
        self.b.mem(nsi=0xC2000000)                                                          # the 800 tap, divider 1
        self.assertIn("NSI (interconnect) 800 MHz, set by the kernel at every start", self.b.run("nsi", "status").stdout)
        self.assertIn("nsi_boot=800\nnsi_dt=800", self.b.run("json").stdout)
        # 800 chosen for 6.6 only: 7.x says 600 is its choice, and json the same
        (self.b.root / "etc/a7a/nsi-boot-7x").unlink()
        (b / "assigned-clock-rates").write_bytes(struct.pack(">2I", 600000000, 90316800))
        (b / "assigned-clock-parents").write_bytes(struct.pack(">3I", 8, 7, 0))
        self.b.mem(nsi=0xC3000000)
        out = self.b.run("nsi", "status").stdout
        self.assertIn("800 chosen for the vendor's kernel, 600 on Linux 7.x", out)
        self.assertNotIn("REBOOT", out)
        self.assertIn("nsi_boot=600\nnsi_dt=600", self.b.run("json").stdout)
        self.assertIn("\nnsi_boot66=800\n", self.b.run("json").stdout)              # the panel names it


    T13 = "usr/lib/linux-image-7.3.6-a7a73-t13-oc/allwinner/sun60i-a733-cubie-a7a.dtb"

    def running_7x(self, rate=600):
        """booted from a 7.x tree: no vendor NSI node; the CCU's assigned clocks give NSI's rate and source"""
        shutil.rmtree(self.b.root / "sys/firmware/devicetree/base/soc@3000000")
        b = self.b.root / "sys/firmware/devicetree/base/soc/clock-controller@2002000"
        b.mkdir(parents=True)
        (b / "assigned-clocks").write_bytes(struct.pack(">4I", 8, 276, 8, 35))
        (b / "assigned-clock-rates").write_bytes(struct.pack(">2I", rate * 1000000, 90316800))
        (b / "assigned-clock-parents").write_bytes(struct.pack(">3I", 8, 5 if rate == 800 else 7, 0))
        self.b.stub("uname", '[ "$1" = -r ] && echo 7.3.6-test || /usr/bin/uname "$@"')
        self.b.mem(nsi=0xC2000000 if rate == 800 else 0xC3000000)

    def test_plain_800_after_7x_puts_the_7x_trees_back_to_600(self):
        # 800 for the vendor's trees only is a choice of its own: the 7.x choice is withdrawn, not kept for
        # a7a-nsi.service to bring back (review 2026-12-10)
        t13 = self.ml(self.T13)
        before = self.dts(t13)
        self.assertEqual(self.b.run("nsi", "boot", "800", "--7x").returncode, 0)
        self.assertEqual(self.get(t13, "assigned-clock-rates"), ["800000000", "90316800"])
        r = self.b.run("nsi", "boot", "800")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"{t13}: NSI 600", r.stdout)
        self.assertIn("the Linux 7.x trees stay at 600", r.stdout)
        self.assertEqual(self.dts(t13), before)
        self.assertFalse((self.b.root / "etc/a7a/nsi-boot-7x").exists())
        self.assertEqual(self.b.read(self.b.root / "etc/a7a/nsi-boot"), "800")
        self.assertEqual(self.b.run("nsi", "reapply").returncode, 0)
        self.assertEqual(self.dts(t13), before)

    def test_a_7x_choice_that_cannot_be_withdrawn_leaves_the_choice_file_alone(self):
        self.ml(self.T13)
        self.b.put(self.b.root / "etc/a7a/nsi-boot-7x", 800)
        self.b.stub("rm", '[ "${@: -1}" = "%s" ] && exit 1; exec /usr/bin/rm "$@"' % (self.b.root / "etc/a7a/nsi-boot-7x"))
        r = self.b.run("nsi", "boot", "800")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("could not be removed", r.stdout)
        self.assertFalse((self.b.root / "etc/a7a/nsi-boot").exists())       # no fresh nsi-boot beside the old 7x file

    def test_a_leftover_7x_choice_is_not_brought_back(self):
        t13 = self.ml(self.T13)
        before = self.dts(t13)
        self.b.put(self.b.root / "etc/a7a/nsi-boot-7x", 800)                  # left behind; nsi-boot itself absent
        r = self.b.run("nsi", "boot", "800")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((self.b.root / "etc/a7a/nsi-boot-7x").exists())
        self.assertEqual(self.b.run("nsi", "reapply").returncode, 0)
        self.assertEqual(self.dts(t13), before)

    def test_plain_800_while_7x_runs_says_this_kernel_stays_at_600(self):
        t13 = self.ml(self.T13)
        self.b.put(self.b.ext, f"default t13\nlabel t13\n\tlinux /boot/vmlinuz-7.3.6\n\tfdtdir {t13.parent.parent}/\n\tappend root=/dev/mmcblk0p3")
        self.running_7x(600)
        r = self.b.run("nsi", "boot", "800")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("This kernel (Linux 7.x) stays at 600", r.stdout)
        self.assertNotIn("REBOOT", r.stdout)
        self.assertNotIn("has no NSI setting", r.stdout)
        r = self.b.run("nsi", "boot", "800", "--7x")
        self.assertIn("REBOOT to apply", r.stdout)
        self.assertNotIn("has no NSI setting", r.stdout)

    def test_plain_800_from_a_7x_tree_without_the_setting_offers_no_7x(self):
        self.running_7x(600)
        (self.b.root / "sys/firmware/devicetree/base/soc/clock-controller@2002000/assigned-clock-parents").unlink()  # t12
        r = self.b.run("nsi", "boot", "800")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("for it too", r.stdout)
        self.assertIn("This kernel's device tree has no NSI setting this tool switches", r.stdout)

    def test_check_names_the_command_that_puts_a_7x_tree_right(self):
        self.assertEqual(self.b.run("nsi", "boot", "800").returncode, 0)
        t13 = self.ml(self.T13, rate=800000000, parents="assigned-clock-parents = <&ccu 5>, <0>;")
        out = self.b.run("check").stdout
        self.assertIn("linux-image-7.3.6-a7a73-t13-oc (800, chosen 600) ('a7a-clock nsi boot 800' sets every tree)", out)
        self.assertEqual(self.b.run("nsi", "boot", "800").returncode, 0)                  # what it names
        self.assertEqual(self.get(t13, "assigned-clock-rates"), ["600000000", "90316800"])
        self.assertNotIn("not as chosen", self.b.run("check").stdout)

    def test_check_names_a_7x_tree_it_does_not_know_apart(self):
        self.ml("usr/lib/linux-image-7.3.6-a7a73-t13/allwinner/sun60i-a733-cubie-a7a.dtb",
                parents="assigned-clock-parents = <&ccu 7>, <&ccu 9>;")
        out = self.b.run("check").stdout
        self.assertNotIn("not as chosen", out)
        self.assertIn("a Linux 7.x tree whose NSI setting this tool does not know (left as it is): linux-image-7.3.6-a7a73-t13", out)

    def test_check_on_7x_at_800_names_the_7x_command(self):
        self.ml(self.T13)
        self.assertEqual(self.b.run("nsi", "boot", "800", "--7x").returncode, 0)
        self.running_7x(800)
        self.assertIn("PASS  NSI at 800 MHz, set by the kernel at every start (a7a-clock nsi boot 800 --7x)", self.b.run("check").stdout)
        self.assertEqual(self.b.run("nsi", "boot", "800").returncode, 0)                  # 800 for 6.6 only now
        out = self.b.run("check").stdout
        self.assertIn("PASS  NSI at 800 MHz, set by the kernel at this start\n", out)
        self.assertIn("NSI at every start: 600 chosen, the running device tree starts it at 800: REBOOT to apply", out)

    def test_check_on_6_6_names_the_7x_command_while_7x_is_chosen_too(self):
        # the plain command it named would put the 7.x trees back to 600 (the board, 2026-12-10 17:37)
        self.ml(self.T13)
        self.assertEqual(self.b.run("nsi", "boot", "800", "--7x").returncode, 0)
        self.running(800)
        self.b.mem(nsi=0xC2000000)
        self.assertIn("PASS  NSI at 800 MHz, set by the kernel at every start (a7a-clock nsi boot 800 --7x)\n", self.b.run("check").stdout)
        self.assertEqual(self.b.run("nsi", "boot", "800").returncode, 0)                  # 800 for 6.6 only
        self.assertIn("PASS  NSI at 800 MHz, set by the kernel at every start (a7a-clock nsi boot 800)\n", self.b.run("check").stdout)

    def test_switching_now_names_the_7x_command_while_7x_is_chosen_too(self):
        # `nsi 800` without --force is refused with the next-start command; on 6.6 that is --7x while 7.x is chosen
        # too, and always on 7.x (review 2026-12-10)
        self.ml(self.T13)
        self.b.mem(nsi=0xC3000000)
        r = self.b.run("nsi", "800")
        self.assertIn("'a7a-clock nsi boot 800' sets it from the next start", r.stdout)
        self.assertEqual(self.b.run("nsi", "boot", "800", "--7x").returncode, 0)
        self.running(600)
        self.b.mem(nsi=0xC3000000)
        for running_7x in (False, True):
            with self.subTest(running_7x=running_7x):
                if running_7x:
                    self.running_7x(600)
                r = self.b.run("nsi", "800")
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("'a7a-clock nsi boot 800 --7x' sets it from the next start", r.stdout)


def difflib_lines(a, b):
    import difflib
    return [l for l in difflib.unified_diff(a.splitlines(), b.splitlines(), lineterm="", n=0)
            if l[:1] in "+-" and not l.startswith(("+++", "---"))]


class PastLimitTest(Base):
    """The settings past the tested limit (2026-12-06, the owner: "control of the clocks past the point of crashing, with
    warnings"): the DSU at 1560, GPU clocks above 1008, the extreme CPU steps (boost) and the boot firmware's memory
    clock. Each asks for --force (the GPU warns: its entry is applied at the next start) and says what happened."""

    def test_dsu_1560_only_with_force_at_1300_mv(self):
        r = self.b.run("dsu", "1560")
        self.assertEqual(r.returncode, 1)
        self.assertIn("DSU/L3 not touched: 1560 MHz is past the tested limit", r.stdout)
        self.assertNotIn("insmod", self.b.calls())
        r = self.b.run("dsu", "1560", "--force")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("freq=1560000000 uv=1300000", self.b.calls())
        self.assertIn("DSU/L3 -> forced 1560 MHz @ 1300 mV: past the tested limit", r.stdout)
        for bad in ("1400", "1600"):                                  # only the one tried rate past 1352
            with self.subTest(bad=bad):
                r = self.b.run("dsu", bad, "--force")
                self.assertEqual(r.returncode, 1)
                self.assertIn("or 1560 past the tested limit (--force)", r.stdout)
        self.assertEqual(self.b.run("dsu", "1352").returncode, 0)    # the validated rung: no --force
        self.b.clk(gpu=1008000000, dsu=1560000000)
        self.assertIn("WARN  DSU/L3 at 1560 MHz: past the tested limit", self.b.run("check").stdout)

    def test_a_gpu_clock_above_1200_says_it_is_past_the_tested_limit(self):
        r = self.b.run("gpu", "1300")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Past the tested limit: on this board 1296 froze Vice City", r.stdout)
        for clk in ("1008", "1104", "1152", "1200"):                   # held in the game (1200 at its 960 mV)
            with self.subTest(clk=clk):
                r = self.b.run("gpu", clk)
                self.assertNotIn("Past the tested limit", r.stdout)
                self.assertNotIn("Below the tested voltage", r.stdout)
        self.assertIn("GPU -> 1200 MHz @ 960 mV", self.b.run("gpu", "1200").stdout)
        self.assertIn("Below the tested voltage: 1200 MHz at 920 mV did not hold in games", self.b.run("gpu", "1200", "920").stdout)

    def boost(self, on=0, big="2678000", little="2236000 2288000"):
        """the running tree has the extreme steps: cpufreq's boost switch and its boost frequencies"""
        self.b.put(self.b.root / "sys/devices/system/cpu/cpufreq/boost", on)
        self.b.put(self.b.cpu / "policy6/scaling_boost_frequencies", big)
        self.b.put(self.b.cpu / "policy0/scaling_boost_frequencies", little)
        self.b.put(self.b.root / "sys/module/ccu_sun60iw2_cpupll/parameters/cpu_b_max_mhz", 2600)
        self.b.put(self.b.root / "sys/module/ccu_sun60iw2_cpupll/parameters/cpu_l_max_mhz", 0)

    def test_extreme_steps_on_only_with_force_off_with_any_profile(self):
        r = self.b.run("cpu-extreme", "on", "--force")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not in this start's device tree: 'a7a-clock cpu-extreme trees add', then restart", r.stdout)
        self.boost()
        r = self.b.run("cpu-extreme", "on")
        self.assertEqual(r.returncode, 1)
        self.assertIn("CPU extreme steps not turned on: they are past the tested limit", r.stdout)
        self.assertEqual(self.b.read(self.b.root / "sys/devices/system/cpu/cpufreq/boost"), "0")
        self.b.put(self.b.cpu / "policy0/scaling_max_freq", 2080000)       # Performance's caps
        self.b.put(self.b.cpu / "policy6/scaling_max_freq", 2600000)
        r = self.b.run("cpu-extreme", "on", "--force")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("CPU extreme steps ON until the next restart or profile: A76 2678, A55 2236/2288 MHz", r.stdout)
        self.assertEqual(self.b.read(self.b.root / "sys/devices/system/cpu/cpufreq/boost"), "1")
        self.assertEqual(self.b.read(self.b.root / "sys/module/ccu_sun60iw2_cpupll/parameters/cpu_b_max_mhz"), "2678")
        self.assertEqual(self.b.read(self.b.root / "sys/module/ccu_sun60iw2_cpupll/parameters/cpu_l_max_mhz"), "2288")
        # the kernel set each cap to the new top when boost changed (on the board): the caps as they were
        self.assertEqual((self.b.read(self.b.cpu / "policy0/scaling_max_freq"), self.b.read(self.b.cpu / "policy6/scaling_max_freq")),
                         ("2080000", "2600000"))
        self.assertIn("ON until the next restart or profile", self.b.run("cpu-extreme", "status").stdout)
        self.assertIn("WARN  CPU extreme steps ON until the next restart or profile", self.b.run("check").stdout)
        # picked by hand while on; not an operating point while off
        r = self.b.run("cpumax", "2288", "2678")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.b.read(self.b.cpu / "policy6/scaling_max_freq"), "2678000")
        for args in (("power", "balanced"), ("profile", "oc"), ("cpu-extreme", "off")):
            with self.subTest(args=args):
                self.boost(on=1)
                self.b.put(self.b.root / "sys/module/ccu_sun60iw2_cpupll/parameters/cpu_b_max_mhz", 2678)
                self.assertEqual(self.b.run(*args).returncode, 0)
                self.assertEqual(self.b.read(self.b.root / "sys/devices/system/cpu/cpufreq/boost"), "0")
                self.assertEqual(self.b.read(self.b.root / "sys/module/ccu_sun60iw2_cpupll/parameters/cpu_b_max_mhz"), "2600")
                self.assertEqual(self.b.read(self.b.root / "sys/module/ccu_sun60iw2_cpupll/parameters/cpu_l_max_mhz"), "0")
        r = self.b.run("cpumax", "2288", "2600")
        self.assertEqual(r.returncode, 1)
        self.assertIn("little: 2288 MHz is not an OPP", r.stdout)
        # off with caps above the tested tops: at most the top (cpuinfo_max_freq once boost is off)
        self.boost(on=1)
        self.b.put(self.b.cpu / "policy0/scaling_max_freq", 2288000)
        self.b.put(self.b.cpu / "policy6/scaling_max_freq", 2678000)
        self.assertEqual(self.b.run("cpu-extreme", "off").returncode, 0)
        self.assertEqual((self.b.read(self.b.cpu / "policy0/scaling_max_freq"), self.b.read(self.b.cpu / "policy6/scaling_max_freq")),
                         ("2184000", "2600000"))

    def test_a_stale_extreme_top_is_never_taken_as_the_top(self):
        # once boost was on, this kernel keeps cpuinfo_max_freq at the extreme top (2026-12-06, on the board)
        self.boost(on=0)
        self.b.put(self.b.cpu / "policy6/cpuinfo_max_freq", 2678000)
        self.b.put(self.b.cpu / "policy0/cpuinfo_max_freq", 2288000)
        self.assertEqual(self.b.run("power", "performance").returncode, 0)
        self.assertEqual(self.b.read(self.b.cpu / "policy6/scaling_max_freq"), "2496000")
        for args in (("profile", "oc"), ("cpumax", "max", "max")):
            with self.subTest(args=args):
                self.assertEqual(self.b.run(*args).returncode, 0)
                self.assertEqual((self.b.read(self.b.cpu / "policy0/scaling_max_freq"), self.b.read(self.b.cpu / "policy6/scaling_max_freq")),
                                 ("2184000", "2600000"))
        self.b.put(self.b.cpu / "policy6/scaling_max_freq", 2678000)          # the state the board was left in
        self.assertIn("FAIL  A76 (big): capped at 2678 MHz, above the 2600 MHz top with the extreme steps off", self.b.run("check").stdout)

    def test_the_cpu_check_reads_the_top_without_the_extreme_steps(self):
        self.boost(on=1)
        self.b.put(self.b.cpu / "policy6/cpuinfo_max_freq", 2678000)       # boost on lifts it
        r = self.b.run("check")
        self.assertIn("PASS  A76 (big): operating points up to 2600 MHz", r.stdout)

    # the boot firmware's memory clock, on a fake SD card: boot0 at sector 256 and its copy at 2064
    @staticmethod
    def boot0(clock, length=245760):          # the card's: 480 sectors
        b = bytearray(length)
        b[4:12] = b"eGON.BT0"
        struct.pack_into("<II", b, 12, 0x5F0A6C39, length)
        for i in range(32, length, 61):
            b[i] = (i * 7) & 0xFF
        struct.pack_into("<H", b, 1140, clock)
        struct.pack_into("<I", b, 12, sum(struct.unpack(f"<{length // 4}I", bytes(b))) & 0xFFFFFFFF)
        return bytes(b)

    def card(self, first=2136, copy=2136, root="/dev/mmcblk0p3"):
        sd = self.b.root / "dev/mmcblk0"
        with open(sd, "wb") as f:
            f.truncate(32 * 1024 * 1024)
            f.seek(256 * 512); f.write(self.boot0(first))
            f.seek(2064 * 512); f.write(self.boot0(copy))
            f.seek(24496 * 512); f.write(b"\xa5" * 4096)                 # the stored training results
        self.b.stub("findmnt", f'echo "{self.b.root}{root}"')
        return sd

    def area(self, sd, sector, count):
        with open(sd, "rb") as f:
            f.seek(sector * 512)
            return f.read(count * 512)

    def test_ram_boot_past_2136_only_with_force_and_back_exactly(self):
        sd = self.card()
        before = sd.read_bytes()[:16 * 1024 * 1024]
        self.assertIn("memory at power-on: the boot firmware trains it at 2136 MHz", self.b.run("ram-boot", "status").stdout)
        r = self.b.run("ram-boot", "2184")
        self.assertEqual(r.returncode, 1)
        self.assertIn("2184 MHz is past the tested limit", r.stdout)
        self.assertIn("written back from another computer (the command says how)", r.stdout)
        self.assertEqual(sd.read_bytes()[:16 * 1024 * 1024], before)
        r = self.b.run("ram-boot", "2184", "--force")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("memory at power-on -> 2184 MHz (past the tested limit)", r.stdout)
        self.assertIn("Before restarting, copy", r.stdout)                  # how to put it back from another computer
        self.assertIn("skip=256 seek=256 count=480 conv=notrunc,fsync", r.stdout)
        self.assertIn("skip=24496 seek=24496 count=8 conv=notrunc,fsync", r.stdout)
        self.assertEqual(self.area(sd, 256, 480), self.boot0(2184))           # the clock and the checksum, nothing else
        self.assertEqual(self.area(sd, 2064, 480), self.boot0(2136))          # the copy stays
        self.assertEqual(self.area(sd, 24496, 8), bytes(4096))               # trained again at the next start
        kept = self.b.root / "var/lib/a7a/boot-area-before-ram.img"
        self.assertEqual(kept.read_bytes(), before)
        self.assertIn("2184 MHz (past the tested limit", self.b.run("ram-boot", "status").stdout)
        self.assertIn("ram_boot=2184", self.b.run("json").stdout)
        self.assertEqual(self.b.run("ram-boot", "2160", "--force").returncode, 0)   # from one past step to the other
        self.assertEqual(self.area(sd, 256, 480), self.boot0(2160))
        r = self.b.run("ram-boot", "2136")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("as they were before the first ram-boot", r.stdout)
        self.assertEqual(sd.read_bytes()[:16 * 1024 * 1024], before)        # boot0 and its training results as they were
        r = self.b.run("ram-boot", "2136")
        self.assertIn("already 2136 MHz: nothing written", r.stdout)

    def test_ram_boot_leaves_a_firmware_it_does_not_know_alone(self):
        for kw, why in ((dict(copy=2040), "its copy at 2064: 2040 MHz"),            # the standard image's
                        (dict(first=2136, root="/dev/sda2"), "did not start from")):
            with self.subTest(why=why):
                sd = self.card(**kw)
                before = sd.read_bytes()[:16 * 1024 * 1024]
                r = self.b.run("ram-boot", "2184", "--force")
                self.assertEqual(r.returncode, 1)
                self.assertIn(why, r.stdout)
                self.assertEqual(sd.read_bytes()[:16 * 1024 * 1024], before)
        sd = self.card()
        with open(sd, "r+b") as f:                                            # a damaged boot0: its checksum fails
            f.seek(256 * 512 + 4000); f.write(b"\x01")
        before = sd.read_bytes()[:16 * 1024 * 1024]
        r = self.b.run("ram-boot", "2184", "--force")
        self.assertEqual(r.returncode, 1)
        self.assertIn("the boot0 at sector 256 does not check: 'a7a-clock ram-boot 2136' first", r.stdout)
        self.assertEqual(sd.read_bytes()[:16 * 1024 * 1024], before)
        self.assertNotIn("ram_boot=", self.b.run("json").stdout)
        self.assertIn("the boot0 at sector 256 does not check (damaged?)", self.b.run("ram-boot", "status").stdout)

    def test_ram_boot_2136_without_the_kept_area_touches_nothing(self):
        sd = self.card(first=2184)
        before = sd.read_bytes()[:16 * 1024 * 1024]
        r = self.b.run("ram-boot", "2136")
        self.assertEqual(r.returncode, 1)
        self.assertIn("boot-area-before-ram.img (the boot area as it was) is missing or does not check", r.stdout)
        self.assertEqual(sd.read_bytes()[:16 * 1024 * 1024], before)

    KEPT = "var/lib/a7a/boot-area-before-ram.img"

    def test_a_damaged_boot0_at_256_is_put_back_from_the_kept_area(self):
        sd = self.card()
        before = sd.read_bytes()[:16 * 1024 * 1024]
        self.assertEqual(self.b.run("ram-boot", "2160", "--force").returncode, 0)
        with open(sd, "r+b") as f:                                            # a write cut short, a card error
            f.seek(256 * 512 + 4000); f.write(b"\x01")
        r = self.b.run("ram-boot", "2136")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sd.read_bytes()[:16 * 1024 * 1024], before)

    def test_a_short_kept_area_is_never_trusted(self):
        sd = self.card()
        kept = self.b.root / self.KEPT
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_bytes(sd.read_bytes()[:2 * 1024 * 1024])                   # a dd cut short (disk full, Ctrl-C)
        before = sd.read_bytes()[:16 * 1024 * 1024]
        r = self.b.run("ram-boot", "2184", "--force")                         # the card is still the 2136 one: kept again
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(kept.read_bytes(), before)
        self.assertEqual(self.b.run("ram-boot", "2136").returncode, 0)
        self.assertEqual(sd.read_bytes()[:16 * 1024 * 1024], before)        # training results too
        # short again while the card holds 2184: nothing to keep from, so nothing written either way
        self.assertEqual(self.b.run("ram-boot", "2184", "--force").returncode, 0)
        kept.write_bytes(kept.read_bytes()[:2 * 1024 * 1024])
        on_card = sd.read_bytes()[:16 * 1024 * 1024]
        for args in (("ram-boot", "2160", "--force"), ("ram-boot", "2136")):
            with self.subTest(args=args):
                r = self.b.run(*args)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertEqual(sd.read_bytes()[:16 * 1024 * 1024], on_card)

    def test_the_training_results_go_first_and_a_failed_write_says_do_not_restart(self):
        sd = self.card()
        self.b.stub("dd", 'case "$*" in *seek=256*) echo "dd: error writing: Input/output error" >&2; exit 1 ;; esac; exec /usr/bin/dd "$@"')
        r = self.b.run("ram-boot", "2184", "--force")
        self.assertEqual(r.returncode, 1)
        self.assertIn("the boot firmware could not be written: do not restart", r.stdout)
        self.assertEqual(self.area(sd, 256, 480), self.boot0(2136))           # the firmware as it was
        self.assertEqual(self.area(sd, 24496, 8), bytes(4096))               # its results emptied first: it trains again

    def test_check_after_a_ram_boot_warns_instead_of_failing(self):
        sd = self.card()
        self.assertEqual(self.b.run("ram-boot", "2184", "--force").returncode, 0)
        r = self.b.run("check")
        self.assertIn("WARN  memory controller: the boot firmware trains 2184 MHz from the next start", r.stdout)
        self.b.put(self.b.dmc / "available_frequencies", "427200000 854400000 1220571428 2184000000")   # restarted
        self.b.put(self.b.dmc / "cur_freq", 2184000000)
        r = self.b.run("check")
        self.assertIn("WARN  memory controller: at 2184 MHz from the boot firmware (a7a-clock ram-boot): past the tested limit", r.stdout)
        self.assertNotIn("FAIL", r.stdout)

    def test_lift_the_caps_goes_to_the_tested_tops_also_with_the_extreme_steps_on(self):
        self.boost(on=1)
        self.assertEqual(self.b.run("cpumax", "max", "max").returncode, 0)
        self.assertEqual((self.b.read(self.b.cpu / "policy0/scaling_max_freq"), self.b.read(self.b.cpu / "policy6/scaling_max_freq")),
                         ("2184000", "2600000"))


@unittest.skipUnless(shutil.which("dtc"), "dtc needed")
class ExtremeTreesTest(Base):
    """`a7a-clock cpu-extreme trees add|remove`: the extreme CPU steps as turbo points in the oc device trees (real
    trees compiled here), the standard tree (its tables end lower) left alone."""
    TREE = """/dts-v1/;
/ {
	cluster0-opp-table {
		compatible = "allwinner,sun50i-operating-points";
		opp-shared;

		opp@1196000000 {
			opp-hz = <0x00 0x474a2b00>;
			clock-latency-ns = <244144>;
			opp-microvolt-26m-vf0000 = <0>;
			opp-microvolt-26m-vf0400 = <900000>;
		};

		opp@%(l)d000000 {
			opp-hz = <0x00 %(lhz)s>;
			clock-latency-ns = <244144>;
			opp-microvolt-26m-vf0000 = <0>;
			opp-microvolt-26m-vf0400 = <1300000>;
		};
	};

	cluster1-opp-table {
		compatible = "allwinner,sun50i-operating-points";
		opp-shared;

		opp@%(b)d000000 {
			opp-hz = <0x00 %(bhz)s>;
			clock-latency-ns = <244144>;
			opp-microvolt-26m-vf0000 = <0>;
			opp-microvolt-26m-vf0200 = <1360000>;
			opp-microvolt-26m-vf0400 = <1360000>;
		};
	};
};
"""

    def setUp(self):
        super().setUp()
        self.oc = self.dtb(f"usr/lib/linux-image-{RELEASE}/allwinner/sun60i-a733-cubie-a7a.dtb")
        self.gpu_copy = self.dtb("usr/lib/linux-image-gpu1008v800/allwinner/sun60i-a733-cubie-a7a.dtb")
        self.kept = self.dtb(f"var/lib/a7a/codec/linux-image-{RELEASE}.dtb")
        self.standard = self.dtb(f"usr/lib/linux-image-{RELEASE}-standard/allwinner/sun60i-a733-cubie-a7a.dtb", l=1794, b=2002)
        self.trees = (self.oc, self.gpu_copy, self.kept)
        self.dts = {t: self.decompile(t) for t in self.trees + (self.standard,)}

    def dtb(self, rel, l=2184, b=2600):
        out = self.b.root / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        src = self.b.tmp / (out.parent.parent.name + out.name + ".dts")
        src.write_text(self.TREE % dict(l=l, b=b, lhz=hex(l * 1000000), bhz=hex(b * 1000000)))
        subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(out), str(src)], check=True, capture_output=True)
        return out

    @staticmethod
    def decompile(t):
        return subprocess.run(["dtc", "-q", "-I", "dtb", "-O", "dts", str(t)], capture_output=True, text=True, check=True).stdout

    def test_add_puts_the_three_turbo_points_into_every_oc_tree_and_remove_takes_them_out(self):
        r = self.b.run("cpu-extreme", "trees", "add")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("off until 'a7a-clock cpu-extreme on --force'", r.stdout)
        self.assertIn("REBOOT", r.stdout)
        for t in self.trees:
            d = self.decompile(t)
            for mhz, uv in ((2678, 1460000), (2236, 1340000), (2288, 1460000)):
                i = d.index(f"opp@{mhz}000000 {{")
                node = d[i:d.index("};", i)]
                self.assertIn("turbo-mode;", node, (t, mhz))
                self.assertIn(f"opp-hz = <0x00 {mhz * 1000000:#x}>;", node)
                self.assertIn(f"opp-microvolt-26m-vf0400 = <{uv:#x}>;", node)
                self.assertIn("opp-microvolt-26m-vf0000 = <0x00>;", node)          # a bin that does not run it stays so
            self.assertEqual([l for l in self.dts[t].splitlines() if l not in d.splitlines()], [], t)   # nothing else changed
        self.assertEqual(self.decompile(self.standard), self.dts[self.standard])
        self.assertIn("in the tree", self.b.run("cpu-extreme", "status").stdout)
        added = {t: t.read_bytes() for t in self.trees}
        self.assertEqual(self.b.run("cpu-extreme", "trees", "add").returncode, 0)          # again: nothing changes
        self.assertEqual({t: t.read_bytes() for t in self.trees}, added)
        r = self.b.run("cpu-extreme", "trees", "remove")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for t in self.trees:
            self.assertEqual(self.decompile(t), self.dts[t], t)

    def test_add_is_refused_without_an_oc_tree_and_on_a_point_not_its_own(self):
        for t in (self.oc, self.gpu_copy):
            t.unlink()
        r = self.b.run("cpu-extreme", "trees", "add")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no device tree of the board has the oc CPU tables", r.stdout)
        self.assertEqual(self.decompile(self.kept), self.dts[self.kept])
        self.oc = self.dtb(f"usr/lib/linux-image-{RELEASE}/allwinner/sun60i-a733-cubie-a7a.dtb")
        odd = self.b.root / "usr/lib/linux-image-gpu1200v920/allwinner/sun60i-a733-cubie-a7a.dtb"
        odd.parent.mkdir(parents=True)
        src = self.b.tmp / "odd.dts"                                   # beside the 2600 top, a 2678 point that is not a turbo one
        extra = "\n\t\topp@2678000000 {\n\t\t\topp-hz = <0x00 0x9fa0d980>;\n\t\t};\n\t};\n};\n"
        src.write_text((self.TREE % dict(l=2184, b=2600, lhz=hex(2184000000), bhz=hex(2600000000))).rstrip()[:-len("\t};\n};")].rstrip() + "\n" + extra)
        subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(odd), str(src)], check=True, capture_output=True)
        before = self.oc.read_bytes()
        r = self.b.run("cpu-extreme", "trees", "add")
        self.assertEqual(r.returncode, 1)
        self.assertIn("nothing was changed", r.stdout)
        self.assertEqual(self.oc.read_bytes(), before)


ML_RELEASE = "7.3.6-test"


class FakeMainline(FakeBoard):
    """The same board under a Linux 7.x kernel (a7a-linux-7.3, t12 as measured on 2026-12-10): no memory or NPU
    devfreq, the GPU's devfreq of pvrsrvkm with its gpu_mhz, vipcore's npu_mhz, the clock tree's and the regulators'
    mainline names, the GPU table in the device tree, the A55's 2184 MHz top as a boost step, no DSU module."""

    def __init__(self):
        super().__init__()
        shutil.rmtree(self.dmc)
        shutil.rmtree(self.npu)
        self.stub("uname", f'[ "$1" = -r ] && echo {ML_RELEASE} || /usr/bin/uname "$@"')
        self.stub("modinfo", f'echo "{ML_RELEASE} SMP preempt mod_unload aarch64"')
        for m in ("dsu_oc", "dsu_dyn"):
            (self.root / f"usr/local/lib/a7a/dsu/{RELEASE}/{m}.ko").unlink()
        # the 6.6 tree's GPU node and PLL limit are not in 7.x's tree
        shutil.rmtree(self.root / "proc/device-tree/soc@3000000")
        self.gpu = self.root / "sys/class/devfreq/1800000.gpu"
        for f, v in (("cur_freq", 1152000000), ("target_freq", 1152000000), ("max_freq", 1152000000),
                     ("min_freq", 400000000), ("governor", "performance"),
                     ("available_frequencies", "400000000 600000000 800000000 1152000000")):
            self.put(self.gpu / f, v)
        self.put(self.root / "sys/module/pvrsrvkm/parameters/gpu_mhz", 1152)
        self.put(self.root / "sys/module/vipcore/parameters/npu_mhz", 1008)
        for mhz, uv in ((400, 800000), (600, 800000), (800, 840000), (1008, 960000), (1104, 960000), (1152, 960000),
                        (1200, 980000)):
            o = self.root / f"proc/device-tree/opp-table-gpu/opp-{mhz}000000"
            o.mkdir(parents=True)
            (o / "opp-hz").write_bytes(struct.pack(">II", 0, mhz * 1000000))
            (o / "opp-microvolt").write_bytes(struct.pack(">I", uv))
        shutil.rmtree(self.root / "sys/class/regulator")
        self.put(self.root / "sys/class/regulator/regulator.7/name", "vdd-gpu")
        self.put(self.root / "sys/class/regulator/regulator.7/microvolts", 960000)
        self.put(self.cpu / "policy0/scaling_boost_frequencies", "2184000 ")
        self.put(self.cpu / "policy6/scaling_boost_frequencies", "")
        self.put(self.root / "sys/devices/system/cpu/cpufreq/boost", 0)
        for pol, top, opps in (("policy0", 2080000, "416000 1196000 2080000"),
                               ("policy6", 2600000, "408000 1508000 2392000 2496000 2600000")):
            for f in ("cpuinfo_max_freq", "scaling_max_freq", "scaling_cur_freq", "cpuinfo_cur_freq"):
                self.put(self.cpu / pol / f, top)
            self.put(self.cpu / pol / "scaling_available_frequencies", opps)
        self.mclk()

    def mclk(self, gpu=1152, npu=1008, dsu=780, ddr=2136):
        """the clock tree as 7.x names it (clk_summary's rate in column 5)"""
        rows = (("cpu-dsu", dsu), ("pll-npu", npu), ("npu", npu), ("pll-gpu0", gpu), ("gpu0", gpu),
                ("nsi", 600), ("mbus", 600), ("pll-ddr", ddr), ("dram0", ddr // 4))
        self.put(self.root / "sys/kernel/debug/clk/clk_summary",
                 "\n".join(f"       {n:<28} 1 1 0 {mhz * 1000000} 0 0 50000 Y deviceless no_connection_id" for n, mhz in rows))


class MainlineTest(unittest.TestCase):
    def setUp(self):
        self.b = FakeMainline()
        self.addCleanup(self.b.close)

    def test_status_reads_to_the_end_with_the_clocks_of_7x(self):
        r = self.b.run("status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("No such file", r.stderr)
        self.assertNotIn("syntax error", r.stderr)
        out = r.stdout
        self.assertIn("  1152 MHz (real 1152), governor performance, steps 400 600 800 1152 (the top from pvrsrvkm gpu_mhz=1152; heat steps it down)\n", out)
        self.assertIn("  rail: 960 mV (vdd-gpu; the device tree's table sets it per step)", out)
        self.assertIn("-- RAM: 2136 MHz, trained by the boot firmware at power-on (Linux 7.3 has no memory clock control", out)
        self.assertIn("-- NPU: 1008 MHz (real) from vipcore npu_mhz=1008 (steps: 492 852 1008, each a real clock)\n", out)
        self.assertIn("-- DSU/L3: 780 MHz  (stock: Linux 7.3 has no DSU module)", out)
        self.assertIn("-- CPU extreme steps: off (in the device tree: A55 2184 MHz;", out)
        self.assertIn("-- Temps:", out)

    def test_json_says_nothing_on_stderr(self):
        r = self.b.run("json")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stderr, "")

    def test_the_power_slider_sets_the_governor_and_the_cpu_caps_and_touches_no_memory_or_l3(self):
        for mode, caps in (("power-saver", ("1196000", "1508000")), ("balanced", ("2080000", "2392000")),
                           ("performance", ("2080000", "2496000"))):
            with self.subTest(mode=mode):
                r = self.b.run("power", mode)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual((self.b.read(self.b.cpu / "policy0/scaling_max_freq"),
                                  self.b.read(self.b.cpu / "policy6/scaling_max_freq")), caps)
                self.assertEqual(self.b.read(self.b.cpu / "policy6/scaling_governor"), "schedutil")
                self.assertIn(f"power: {mode} (governor schedutil, CPU caps {int(caps[0]) // 1000}/{int(caps[1]) // 1000} MHz; Linux 7.3: the memory at the boot firmware's clock, the DSU at its stock 780 MHz)", r.stdout)
        self.assertFalse(self.b.dmc.exists())
        self.assertNotIn("insmod", self.b.calls())
        self.assertNotIn("rmmod", self.b.calls())

    def test_the_presets_set_the_cpu_caps_only(self):
        for name, caps in (("eco", ("1196000", "1508000")), ("balanced", ("2080000", "2392000")),
                           ("oc", ("2080000", "2600000")), ("dynoc", ("2080000", "2600000"))):
            with self.subTest(profile=name):
                r = self.b.run("profile", name)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual((self.b.read(self.b.cpu / "policy0/scaling_max_freq"),
                                  self.b.read(self.b.cpu / "policy6/scaling_max_freq")), caps)
                self.assertIn("Linux 7.3: the memory stays at the boot firmware's clock and the DSU at its stock 780 MHz", r.stdout)
        self.assertNotIn("insmod", self.b.calls())
        self.assertEqual(self.b.run("profile", "turbo").returncode, 1)

    def test_the_memory_clock_cannot_be_set_and_says_why(self):
        r = self.b.run("ram", "854")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Linux 7.3 has no memory clock control; the memory runs at 2136 MHz", r.stdout)
        self.assertFalse(self.b.dmc.exists())

    def test_the_npu_clock_is_set_for_the_next_start(self):
        conf = self.b.root / "etc/modprobe.d/a7a-npu.conf"
        for bad in ("500", "abc", ""):
            with self.subTest(arg=bad):
                r = self.b.run("npu", bad) if bad else self.b.run("npu")
                self.assertEqual(r.returncode, 1)
                self.assertIn("492 852 1008", r.stdout)
                self.assertFalse(conf.exists())
        r = self.b.run("npu", "852")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("NPU -> 852 MHz from the next start of a 7.x kernel", r.stdout)
        self.assertIn("\noptions vipcore npu_mhz=852\n", conf.read_text())
        self.assertIn("-- NPU: 1008 MHz (real) from vipcore npu_mhz=1008 (steps: 492 852 1008, each a real clock); from the next 7.x start: 852 MHz", self.b.run("status").stdout)
        self.assertEqual(self.b.run("npu", "1008").returncode, 0)
        self.assertIn("\noptions vipcore npu_mhz=1008\n", conf.read_text())
        self.assertNotIn("from the next", self.b.run("status").stdout.split("-- NPU:")[1].split("\n")[0])

    def test_the_gpu_clock_is_an_operating_point_of_the_tree_set_for_the_next_start(self):
        conf = self.b.root / "etc/modprobe.d/a7a-gpu.conf"
        ext = self.b.ext.read_bytes()
        for args in (("1250",), ("700",), ("abc",), ("1104", "900")):
            with self.subTest(args=args):
                r = self.b.run("gpu", *args)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertFalse(conf.exists())
        self.assertIn("at 960 mV", self.b.run("gpu", "1104", "900").stdout)
        r = self.b.run("gpu", "1104")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("GPU -> 1104 MHz @ 960 mV from the next start of a 7.x kernel", r.stdout)
        self.assertIn("\noptions pvrsrvkm gpu_mhz=1104\n", conf.read_text())
        self.assertEqual(self.b.ext.read_bytes(), ext)            # no boot entry: that is the vendor kernel's way
        self.assertEqual(list((self.b.root / "usr/lib").glob("linux-image-gpu*")), [])
        self.assertIn("; from the next 7.x start: 1104 MHz\n", self.b.run("status").stdout)
        self.assertEqual(self.b.run("gpu", "01200", "980").returncode, 0)
        self.assertIn("gpu_mhz=1200\n", conf.read_text())

    def test_a_choice_that_cannot_be_written_keeps_the_old_one_and_says_so(self):
        # the temporary copy cannot be written (a full /tmp): the file keeps its old line, nothing claims success
        conf = self.b.root / "etc/modprobe.d/a7a-npu.conf"
        self.b.put(conf, "options vipcore npu_mhz=852")
        # (a copy that exists but takes no bytes: the copy step after it would install it empty)
        self.b.stub("mktemp", f't={self.b.tmp}/full.$$; : > "$t"; chmod 444 "$t"; echo "$t"')
        r = self.b.run("npu", "492")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("could not be written: nothing set", r.stdout)
        self.assertNotIn("NPU -> 492", r.stdout)
        self.assertEqual(self.b.read(conf), "options vipcore npu_mhz=852")
        r = self.b.run("gpu", "1104")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse((self.b.root / "etc/modprobe.d/a7a-gpu.conf").exists())

    def test_a_copy_that_arrives_empty_is_not_put_in_place(self):
        conf = self.b.root / "etc/modprobe.d/a7a-npu.conf"
        self.b.put(conf, "options vipcore npu_mhz=852")
        self.b.stub("install", ': > "${@: -1}"')                              # the copy step writes nothing
        r = self.b.run("npu", "492")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("could not be written: nothing set", r.stdout)
        self.assertEqual(self.b.read(conf), "options vipcore npu_mhz=852")
        self.assertFalse(conf.with_name("a7a-npu.conf.a7a-new").exists())

    def test_the_gpu_voltage_is_read_as_a_number(self):
        r = self.b.run("gpu", "1104", "0960")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("gpu_mhz=1104\n", (self.b.root / "etc/modprobe.d/a7a-gpu.conf").read_text())

    def test_the_l3_has_no_module_on_7x(self):
        for arg in ("dyn", "dynoc", "1352"):
            with self.subTest(arg=arg):
                r = self.b.run("dsu", arg)
                self.assertEqual(r.returncode, 1)
                self.assertIn("Linux 7.3 has no DSU module", r.stdout)
        r = self.b.run("dsu", "stock")
        self.assertEqual(r.returncode, 0)
        self.assertIn("stock, 780 MHz", r.stdout)
        self.assertNotIn("insmod", self.b.calls())

    def test_check_passes_on_7x_as_it_runs(self):
        self.b.tuned("a7a-performance")
        self.assertEqual(self.b.run("power", "performance").returncode, 0)
        r = self.b.run("check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("FAIL", r.stdout)
        self.assertNotIn("No such file", r.stderr)
        for line in ("PASS  Linux 7.3's device tree", "PASS  GPU at 1152 MHz @ 960 mV",
                     "PASS  top step 1152 MHz (pvrsrvkm gpu_mhz=1152), governor performance",
                     "PASS  memory at 2136 MHz, the boot firmware's", "PASS  NPU at 1008 MHz (vipcore npu_mhz=1008)",
                     "WARN  DSU/L3 at 780 MHz, stock: Linux 7.3 has no DSU module",
                     "PASS  A76 (big): follows the load up to 2496 MHz, Performance's limit"):
            self.assertIn(line, r.stdout)
        self.assertNotIn("dsu_oc.ko", r.stdout)

    def test_check_fails_on_a_clock_that_is_not_what_was_asked(self):
        self.b.mclk(npu=852)
        r = self.b.run("check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL  NPU at 852 MHz, vipcore npu_mhz asks for 1008", r.stdout)
        self.b.mclk(gpu=1104)
        self.assertIn("FAIL  GPU at 1104 MHz, its driver asked for 1152 MHz", self.b.run("check").stdout)
        self.b.mclk()
        self.b.put(self.b.root / "sys/class/regulator/regulator.7/microvolts", 920000)
        self.assertIn("FAIL  GPU rail at 920 mV, the device tree's table asks for 960 mV at 1152 MHz", self.b.run("check").stdout)
        self.b.put(self.b.root / "sys/class/regulator/regulator.7/microvolts", 960000)
        self.b.put(self.b.gpu / "cur_freq", 800000000)
        self.b.mclk(gpu=800)
        r = self.b.run("check")
        self.assertIn("WARN  GPU at 800 MHz of 1152: stepped down by heat (gpu-thermal)", r.stdout)
        self.assertNotIn("FAIL", r.stdout)

    def test_check_names_a_choice_for_the_next_start(self):
        self.assertEqual(self.b.run("gpu", "1104").returncode, 0)
        self.assertEqual(self.b.run("npu", "852").returncode, 0)
        out = self.b.run("check").stdout
        self.assertIn("WARN  GPU from the next 7.x start: 1104 MHz", out)
        self.assertIn("WARN  NPU from the next 7.x start: 852 MHz", out)
        (self.b.root / "etc/modprobe.d/a7a-gpu.conf").write_text("options pvrsrvkm gpu_mhz=1250\n")
        self.assertIn("FAIL  " + str(self.b.root) + "/etc/modprobe.d/a7a-gpu.conf asks for gpu_mhz=1250: not an operating point", self.b.run("check").stdout)

    def test_check_does_not_judge_a_gpu_step_that_moves_while_it_is_read(self):
        # heat steps the GPU between check's reads: the first read 1152, the clock tree 800, the second read 800
        n = self.b.tmp / "reads"
        n.write_text("0")
        self.b.stub("cat", f'''case "$1" in */1800000.gpu/cur_freq) c=$(cat_n=1 /usr/bin/cat "{n}"); echo $((c + 1)) > "{n}"
  if [ "$c" = 0 ]; then echo 1152000000; else echo 800000000; fi ;; *) exec /usr/bin/cat "$@" ;; esac''')
        self.b.mclk(gpu=800)
        r = self.b.run("check")
        self.assertIn("WARN  the GPU's step moved while it was read (1152, then 800 MHz: heat steps it): run check again", r.stdout)
        self.assertNotIn("FAIL  GPU", r.stdout)

    def test_a_clock_a_hair_off_the_mhz_is_the_mhz(self):
        self.b.put(self.b.root / "sys/kernel/debug/clk/clk_summary",
                   "       gpu0 1 1 0 1151999999 0 0 50000 Y\n       npu 1 1 0 1007999999 0 0 50000 Y\n       pll-ddr 1 1 0 2136000000 0 0 50000 Y\n       cpu-dsu 1 1 0 780000000 0 0 50000 Y")
        r = self.b.run("check")
        self.assertIn("PASS  GPU at 1152 MHz @ 960 mV", r.stdout)
        self.assertIn("PASS  NPU at 1008 MHz", r.stdout)

    def test_an_unreadable_clock_tree_says_so_and_never_prints_a_blank(self):
        self.b.stub("sudo", '[ "$1" = -n ] && shift; case "$*" in *clk_summary*) exit 1 ;; esac; exec "$@"')
        out = self.b.run("status").stdout
        self.assertIn("-- DSU/L3: ? MHz", out)
        self.assertIn("-- RAM: ? MHz", out)
        self.assertIn("  1152 MHz, governor performance", out)
        r = self.b.run("ram", "854")
        self.assertIn("the memory runs at ? MHz", r.stdout)
        self.assertIn("stock, 780 MHz", self.b.run("dsu", "stock").stdout)
        r = self.b.run("check")
        self.assertIn("WARN  the GPU clock cannot be read (clk_summary needs sudo)", r.stdout)
        self.assertIn("== summary:", r.stdout)

    def test_an_empty_gpu_table_is_a_failure_not_the_end_of_check(self):
        self.b.put(self.b.gpu / "available_frequencies", "")
        r = self.b.run("check")
        self.assertIn("FAIL  the GPU driver lists no steps", r.stdout)
        self.assertIn("-- interconnect", r.stdout)
        self.assertIn("== summary:", r.stdout)

    def test_the_rail_is_vdd_gpu_exactly_on_7x(self):
        self.b.put(self.b.root / "sys/class/regulator/regulator.10/name", "dcdc4")       # another PMIC's rail, sorted first
        self.b.put(self.b.root / "sys/class/regulator/regulator.10/microvolts", 1100000)
        self.assertIn("rail: 960 mV", self.b.run("status").stdout)

    def test_check_names_another_modprobe_file_that_sets_the_same_parameter(self):
        self.b.put(self.b.root / "etc/modprobe.d/pvrsrvkm.conf", "options pvrsrvkm gpu_mhz=800")
        out = self.b.run("check").stdout
        self.assertIn(f"WARN  {self.b.root}/etc/modprobe.d/pvrsrvkm.conf sets pvrsrvkm gpu_mhz too", out)

    def test_the_boost_step_turns_on_only_with_force_and_off_with_a_profile(self):
        boost = self.b.root / "sys/devices/system/cpu/cpufreq/boost"
        r = self.b.run("cpu-extreme", "on")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Linux 7.3's tree has boost steps (A55 2184 MHz) past the tested limit", r.stdout)
        self.assertEqual(self.b.read(boost), "0")
        r = self.b.run("cpu-extreme", "on", "--force")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.b.read(boost), "1")
        self.assertIn("A55 2184 MHz can be picked as caps", r.stdout)
        self.assertEqual(self.b.run("power", "balanced").returncode, 0)
        self.assertEqual(self.b.read(boost), "0")

    def test_the_fan_line_finds_7x_thermal_zones(self):
        for i, (zone, t) in enumerate((("cpub-thermal", 41000), ("cpul-thermal", 40000), ("gpu-thermal", 39000), ("ddr-thermal", 38000))):
            self.b.put(self.b.root / f"sys/class/thermal/thermal_zone{i}/type", zone)
            self.b.put(self.b.root / f"sys/class/thermal/thermal_zone{i}/temp", t)
        cd = self.b.root / "sys/class/thermal/cooling_device2"
        for f, v in (("type", "pwm-fan"), ("cur_state", 1), ("max_state", 4)):
            self.b.put(cd / f, v)
        levels = self.b.root / "sys/firmware/devicetree/base/pwm-fan/cooling-levels"
        levels.parent.mkdir(parents=True)
        levels.write_bytes(struct.pack(">5I", 0, 102, 153, 204, 255))
        self.assertIn("-- Fan: 5v wiring, step 1/4 = 40 %  (now A76 41°C, A55 40°C, GPU 39°C)", self.b.run("status").stdout)

    def test_the_vendor_kernels_status_is_as_it_was(self):
        b = FakeBoard()
        self.addCleanup(b.close)
        out = b.run("status").stdout
        self.assertIn("-- RAM (DMC): 2136 MHz  (available: 427 854 1220 2136)", out)
        self.assertNotIn("Linux 6.6", out)


if __name__ == "__main__":
    unittest.main()
