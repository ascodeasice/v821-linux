#!/usr/bin/env python3
"""Tests for fel_loop.py. Everything runs against fake xfel / adb / felcpux / socat
scripts in a temp directory; no real hardware tool is ever started.

    nice -n 19 ionice -c3 python3 -m unittest scripts/test_fel_loop.py -v

The fakes share one JSON state file (FAKE_DIR/state.json):
  fel, fel_at      is the board in FEL (and from which time on)
  adb              does `adb get-state` say "device"
  efex_delay       seconds `adb shell reboot efex` takes to bring FEL back
  reset_to_fel     does `xfel reset` land back in FEL
  clear_works      does `xfel write` of zeros really clear the fake __log_buf
  mem              32-bit registers written with write32
  logbuf           what `xfel read <__log_buf>` returns
  dram_init        has `xfel ddr` run in this power cycle; a DRAM read/write before that
                   wedges the fake board and writes DRAM-BEFORE-DDR to calls.log (every
                   test asserts that line never shows up)
  logbuf_at        time from which `xfel read` of the log buffer returns the content
  flag_sticky      write32 to the boot flag is accepted but the readback keeps bit0 set
  fail_write32     list of addresses whose write32 fails
  plan             one entry per felcpux run: rc, sleep, serial, logbuf, logbuf_delay,
                   fel_after, no_start_add, spawn_child, child_ignores_term, ...
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fel_loop  # noqa: E402

LOGBUF = "0x80a3d0b4"
INIT_LOG = "[    1.0] Linux version 7.2\n[    2.9] Run /init as init process\n"

FAKE_XFEL = r'''#!%(py)s
import json, os, sys, time
D = os.environ["FAKE_DIR"]
s = json.load(open(D + "/state.json"))
a = sys.argv[1:]
open(D + "/calls.log", "a").write(" ".join(a) + "\n")
fel = s["fel"] and time.time() >= s.get("fel_at", 0)
cmd = a[0] if a else ""
def save():
    json.dump(s, open(D + "/state.json", "w"))
if cmd == "version":
    if fel:
        print("AWUSBFEX ID=0x00188200(V821) dflag=0x44 dlength=0x08 scratchpad=0x00045000")
        sys.exit(0)
    print("ERROR: Can't found any FEL device", file=sys.stderr)
    sys.exit(255)
if not fel:
    print("ERROR: no FEL device", file=sys.stderr)
    sys.exit(255)
if cmd in ("write", "read") and not s.get("dram_init"):
    open(D + "/calls.log", "a").write("DRAM-BEFORE-DDR\n")
    print("usb bulk send error", file=sys.stderr)
    sys.exit(255)
if cmd == "write32":
    if a[1] in s.get("fail_write32", []):
        print("write32 failed", file=sys.stderr)
        sys.exit(1)
    s["mem"][a[1]] = int(a[2], 16)
    save()
elif cmd == "read32":
    v = s["mem"].get(a[1], 0)
    if a[1] == "0x4a0001d0" and s.get("flag_sticky"):
        v |= 1
    print("0x%%08x" %% v)
elif cmd == "ddr":
    s["dram_init"] = True
    save()
elif cmd == "reset":
    s["fel"] = s.get("reset_to_fel", True)
    s["fel_at"] = time.time() + s.get("reset_delay", 0)
    s["dram_init"] = False
    save()
elif cmd == "write":
    data = open(a[2], "rb").read()
    if a[1] == "%(logbuf)s":
        if not any(data):
            if s.get("clear_works", True):
                s["logbuf"] = ""
        else:
            s["logbuf"] = data.decode("latin-1")
        save()
elif cmd == "read":
    n = int(a[2], 16)
    data = s["logbuf"].encode("latin-1") if a[1] == "%(logbuf)s" else b""
    if time.time() < s.get("logbuf_at", 0):
        data = b""
    open(a[3], "wb").write(data.ljust(n, b"\0")[:n])
else:
    print("fake xfel: unsupported " + cmd, file=sys.stderr)
    sys.exit(2)
'''

FAKE_ADB = r'''#!%(py)s
import json, os, sys, time
D = os.environ["FAKE_DIR"]
s = json.load(open(D + "/state.json"))
a = sys.argv[1:]
open(D + "/calls.log", "a").write("adb " + " ".join(a) + "\n")
if a[:1] == ["get-state"]:
    if s["adb"]:
        print("device")
        sys.exit(0)
    print("error: no devices/emulators found", file=sys.stderr)
    sys.exit(1)
if a[:3] == ["shell", "reboot", "efex"] and s["adb"]:
    s["fel"], s["adb"], s["dram_init"] = True, False, False
    s["fel_at"] = time.time() + s.get("efex_delay", 0)
    json.dump(s, open(D + "/state.json", "w"))
    sys.exit(0)
sys.exit(1)
'''

FAKE_FELCPUX = r'''#!%(py)s
import argparse, json, os, subprocess, sys, time
D = os.environ["FAKE_DIR"]
p = argparse.ArgumentParser()
for o in ("--fw", "--stub", "--log", "--secs", "--fel-wait", "--serial"):
    p.add_argument(o)
args = p.parse_args()
s = json.load(open(D + "/state.json"))
idx = s.get("runs", 0)
s["runs"] = idx + 1
plan = s["plan"][min(idx, len(s["plan"]) - 1)]
open(D + "/calls.log", "a").write("FELCPUX\n")
open(D + "/felcpux.args", "a").write(json.dumps(sys.argv[1:]) + "\n")
pids = open(D + "/felcpux.pids", "a")
pids.write("%%d\n" %% os.getpid())
pids.flush()
if plan.get("spawn_child"):
    pids.write("%%d\n" %% subprocess.Popen(["sleep", "300"]).pid)
    pids.flush()
if plan.get("child_ignores_term"):
    pids.write("%%d\n" %% subprocess.Popen(
        ["sh", "-c", "trap '' TERM; while :; do sleep 1; done"]).pid)
    pids.flush()
s["logbuf"] = plan.get("logbuf", "")
s["logbuf_at"] = time.time() + plan.get("logbuf_delay", 0)
if not plan.get("no_start_add"):
    s["dram_init"] = True       # felcpux got past its `xfel ddr`
s["fel"] = plan.get("fel_after", True)
json.dump(s, open(D + "/state.json", "w"))
open(args.log, "w").write(plan.get("serial", ""))
if not plan.get("no_start_add"):
    print("  START_ADD readback: 0x83f00000 (want 0x83f00000)", flush=True)
if plan.get("message"):
    print(plan["message"], flush=True)
time.sleep(plan.get("sleep", 0))
sys.exit(plan.get("rc", 0))
'''

FAKE_SOCAT = r'''#!%(py)s
import os, sys, time
D = os.environ["FAKE_DIR"]
open(D + "/socat.args", "a").write(" ".join(sys.argv[1:]) + "\n")
open(D + "/socat.pids", "a").write("%%d\n" %% os.getpid())
for arg in sys.argv[1:]:
    for part in arg.split(","):
        if part.startswith("link="):
            open(part[5:], "w").close()
time.sleep(300)
'''


def pid_alive(pid):
    """Alive and not a zombie."""
    try:
        with open("/proc/%d/stat" % pid) as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def wait_dead(pid, limit=5.0):
    end = time.time() + limit
    while time.time() < end:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    return not pid_alive(pid)


class LoopTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fel-loop-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        fmt = {"py": sys.executable, "logbuf": LOGBUF}
        for name, src in (("xfel", FAKE_XFEL), ("adb", FAKE_ADB), ("socat", FAKE_SOCAT),
                          ("felcpux.py", FAKE_FELCPUX)):
            path = os.path.join(self.bin, name)
            with open(path, "w") as f:
                f.write(src % fmt)
            os.chmod(path, 0o755)
        self.fw = self.touch("fw_payload.bin")
        self.stub = self.touch("a27_stub.bin")
        self.out = os.path.join(self.tmp, "out")
        self.map = os.path.join(self.tmp, "System.map")
        with open(self.map, "w") as f:
            f.write("c0000000 T _start\nc063d0b4 b __log_buf\n")
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("V821_SERIAL", "V821_TOP", "XFEL", "ADB", "SOCAT")}
        self.env.update(FAKE_DIR=self.tmp,
                        XFEL=os.path.join(self.bin, "xfel"),
                        ADB=os.path.join(self.bin, "adb"),
                        SOCAT=os.path.join(self.bin, "socat"))
        self.set_state()

    def touch(self, name):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as f:
            f.write(b"x" * 16)
        return path

    def set_state(self, **kw):
        s = {"fel": True, "adb": False, "mem": {}, "logbuf": "", "plan": [{}]}
        s.update(kw)
        with open(os.path.join(self.tmp, "state.json"), "w") as f:
            json.dump(s, f)

    def argv(self, *extra):
        return [sys.executable, os.path.join(HERE, "fel_loop.py"),
                "--out", self.out, "--fw", self.fw, "--stub", self.stub,
                "--felcpux", os.path.join(self.bin, "felcpux.py"),
                "--system-map", self.map, "--serial-glob", os.path.join(self.tmp, "no-tty*"),
                "--poll", "0.05", "--efex-wait", "2", "--reset-wait", "2",
                "--boot-wait", "0", "--secs", "5", *extra]

    def run_loop(self, *extra, timeout=60):
        r = subprocess.run(self.argv(*extra), env=self.env, capture_output=True,
                           text=True, timeout=timeout)
        self.assertNotIn("DRAM-BEFORE-DDR", self.calls(), "DRAM touched before xfel ddr")
        return r

    def state(self):
        with open(os.path.join(self.tmp, "state.json")) as f:
            return json.load(f)

    def dram_calls(self, calls):
        """Calls that touch DRAM or init it."""
        return [c for c in calls if c.split(" ")[0] in ("write", "read", "ddr")]

    def rows(self):
        with open(os.path.join(self.out, "rounds.jsonl")) as f:
            return [json.loads(line) for line in f if line.strip()]

    def calls(self):
        try:
            with open(os.path.join(self.tmp, "calls.log")) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def felcpux_args(self):
        with open(os.path.join(self.tmp, "felcpux.args")) as f:
            return [json.loads(line) for line in f]

    def pids(self, name):
        with open(os.path.join(self.tmp, name)) as f:
            return [int(x) for x in f.read().split()]

    def serial_file(self):
        return self.touch("fake-serial")


class TestFelLoop(LoopTestBase):
    def test_a_serial_mode_already_in_fel(self):
        self.set_state(plan=[{"serial": "boot...\n" + INIT_LOG + "/ #\n", "logbuf": INIT_LOG}])
        r = self.run_loop("--rounds", "2", "--serial", self.serial_file())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rows = self.rows()
        self.assertEqual([x["round"] for x in rows], [1, 2])
        for x in rows:
            self.assertEqual(x["result"], "ok")
            self.assertEqual(x["fel_method"], "already")
            self.assertEqual(x["clean_reset"], "none")
            self.assertEqual(x["felcpux_rc"], 0)
            self.assertTrue(x["start_add_ok"])
            self.assertTrue(x["serial_init"])
            self.assertIsNone(x["logbuf_init"])     # serial mode: log_buf is not a verdict
            self.assertIsNone(x["logbuf_cleared"])  # ... and DRAM is not touched before felcpux
            for key in ("serial_log", "felcpux_out", "logbuf"):
                self.assertTrue(os.path.exists(x[key]), key)
        self.assertIn("2/2 rounds ok", r.stdout)
        args = self.felcpux_args()[0]
        self.assertEqual(args[args.index("--fel-wait") + 1], "10")
        self.assertEqual(args[args.index("--secs") + 1], "5")
        self.assertEqual(args[args.index("--serial") + 1], self.serial_file())
        # serial mode: nothing touches DRAM until felcpux has run its own `xfel ddr`;
        # afterwards the log_buf is dumped for diagnosis only
        calls = self.calls()
        first = calls.index("FELCPUX")
        self.assertEqual(self.dram_calls(calls[:first]), [])
        self.assertTrue(any(c.startswith("read %s 0x20000" % LOGBUF) for c in calls[first:]))
        self.assertNotIn("reset", calls)                       # no 1a on a healthy run
        self.assertNotIn("write32 0x4a0001d0 0x429b0001", calls)
        # the flag is cleared once more on the way out
        self.assertEqual(calls[-2:], ["write32 0x4a0001d0 0x429b0000", "read32 0x4a0001d0"])
        self.assertIn("cleared on exit", r.stdout)

    def test_a2_serial_only_is_enough(self):
        self.set_state(plan=[{"serial": INIT_LOG, "logbuf": ""}])
        r = self.run_loop("--rounds", "1", "--serial", self.serial_file())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        x = self.rows()[0]
        self.assertTrue(x["serial_init"])
        self.assertIsNone(x["logbuf_init"])
        self.assertEqual(x["result"], "ok")

    def test_a3_serial_found_by_glob(self):
        tty = os.path.join(self.tmp, "ttyFAKE0")
        open(tty, "w").close()
        self.set_state(plan=[{"serial": INIT_LOG}])
        r = self.run_loop("--rounds", "1", "--serial-glob", os.path.join(self.tmp, "ttyFAKE*"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        args = self.felcpux_args()[0]
        self.assertEqual(args[args.index("--serial") + 1], tty)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "socat.args")))

    def test_b_not_in_fel_adb_reboots_to_efex(self):
        self.set_state(fel=False, adb=True, efex_delay=0.3, plan=[{"serial": INIT_LOG}])
        r = self.run_loop("--rounds", "1", "--serial", self.serial_file())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        x = self.rows()[0]
        self.assertEqual(x["fel_method"], "adb-efex")
        self.assertEqual(x["result"], "ok")
        self.assertIn("adb shell reboot efex", self.calls())

    def test_c_no_fel_no_adb_stops_with_exit_2(self):
        self.set_state(fel=False, adb=False)
        r = self.run_loop("--rounds", "5", "--serial", self.serial_file())
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["result"], "no-fel")
        self.assertNotIn("FELCPUX", self.calls())
        self.assertIn("FEL", r.stdout)
        self.assertIn("no-fel=1", r.stdout)

    def test_d_hang_is_killed_with_its_children(self):
        self.set_state(plan=[{"sleep": 300, "spawn_child": True}])
        t0 = time.time()
        r = self.run_loop("--rounds", "1", "--round-timeout", "2",
                          "--serial", self.serial_file())
        self.assertLess(time.time() - t0, 30)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        x = self.rows()[0]
        self.assertEqual(x["result"], "hang")
        self.assertIsNone(x["felcpux_rc"])
        for pid in self.pids("felcpux.pids"):
            self.assertTrue(wait_dead(pid), "pid %d still alive" % pid)

    def test_e_no_init_then_clean_reset_on_fail(self):
        self.set_state(plan=[{"serial": "OpenSBI v1.8\n", "logbuf": "Linux version 7.2\n"},
                             {"serial": INIT_LOG, "logbuf": INIT_LOG}])
        r = self.run_loop("--rounds", "2", "--serial", self.serial_file())
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        rows = self.rows()
        self.assertEqual(rows[0]["result"], "no-init")
        self.assertEqual(rows[0]["clean_reset"], "none")
        self.assertEqual(rows[0]["last_line"], "OpenSBI v1.8")
        self.assertEqual(rows[1]["result"], "ok")
        self.assertEqual(rows[1]["clean_reset"], "1a")
        self.assertEqual(rows[1]["flag_readback"], "0x429b0000")
        calls = self.calls()
        runs = [i for i, c in enumerate(calls) if c == "FELCPUX"]
        between = calls[runs[0]:runs[1]]
        seq = [c for c in between if c in ("write32 0x4a0001d0 0x429b0001", "reset",
                                           "write32 0x4a0001d0 0x429b0000",
                                           "read32 0x4a0001d0")]
        self.assertEqual(seq, ["write32 0x4a0001d0 0x429b0001", "reset",
                               "write32 0x4a0001d0 0x429b0000", "read32 0x4a0001d0"])
        self.assertEqual(calls[:runs[0]].count("reset"), 0)
        self.assertIn("1/2 rounds ok", r.stdout)

    def test_e2_clean_reset_always_and_never(self):
        self.set_state(plan=[{"serial": INIT_LOG}])
        self.run_loop("--rounds", "2", "--serial", self.serial_file(),
                      "--clean-reset", "always")
        self.assertEqual([x["clean_reset"] for x in self.rows()], ["1a", "1a"])
        shutil.rmtree(self.out)
        self.set_state(plan=[{"serial": "nothing"}])
        self.run_loop("--rounds", "2", "--serial", self.serial_file(),
                      "--clean-reset", "never")
        self.assertEqual([x["clean_reset"] for x in self.rows()], ["none", "none"])

    def test_e3_reset_that_never_returns_falls_back_to_adb(self):
        # the reset lands in the stock firmware (adb up, no FEL): efex brings it back
        self.set_state(reset_to_fel=False, adb=True, plan=[{"serial": INIT_LOG}])
        r = self.run_loop("--rounds", "1", "--serial", self.serial_file(),
                          "--clean-reset", "always")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        x = self.rows()[0]
        self.assertEqual(x["clean_reset"], "1a-failed")
        self.assertEqual(x["result"], "ok")
        calls = self.calls()
        efex = calls.index("adb shell reboot efex")
        # back in FEL through adb: the boot flag is written clear there too
        self.assertIn("write32 0x4a0001d0 0x429b0000", calls[efex:calls.index("FELCPUX")])
        self.assertEqual(x["flag_readback"], "0x429b0000")

    def _logbuf_mode(self, socat):
        self.env["SOCAT"] = socat
        self.set_state(mem={"0x42001094": 0x5C000000}, plan=[{"logbuf": INIT_LOG}])
        r = self.run_loop("--rounds", "2", "--boot-wait", "0.2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for x in self.rows():
            self.assertEqual(x["result"], "ok")
            self.assertFalse(x["serial_init"])
            self.assertTrue(x["logbuf_init"])
        # before felcpux: push the A27 into reset (as felcpux.py does), xfel ddr, and only
        # then clear and read back __log_buf
        calls = [c for c in self.calls() if c != "version"]
        self.assertEqual(calls[:6], [
            "read32 0x42001094", "write32 0x42001094 0x40000000", "ddr",
            "write %s %s" % (LOGBUF, os.path.join(self.out, "zeros.bin")),
            "read %s 0x20000 %s" % (LOGBUF, os.path.join(self.out, "clear-check.bin")),
            "FELCPUX"])
        for x in self.rows():
            self.assertTrue(x["logbuf_cleared"])
        args = self.felcpux_args()[0]
        self.assertEqual(args[args.index("--secs") + 1], "1")
        self.assertEqual(args[args.index("--serial") + 1], os.path.join(self.out, "ptyA"))
        return r

    def test_f_logbuf_mode_with_fake_socat(self):
        self._logbuf_mode(os.path.join(self.bin, "socat"))
        for pid in self.pids("socat.pids"):
            self.assertTrue(wait_dead(pid), "socat %d still alive" % pid)
        self.assertEqual(len(self.pids("socat.pids")), 1)    # one pty pair for the whole loop

    @unittest.skipUnless(shutil.which("socat"), "socat not installed")
    def test_f2_logbuf_mode_with_real_socat(self):
        self._logbuf_mode(shutil.which("socat"))
        self.assertFalse(os.path.exists(os.path.join(self.out, "ptyA")))   # socat cleaned up

    def test_f3_judge_serial_without_port_is_a_setup_error(self):
        r = self.run_loop("--judge", "serial")
        self.assertEqual(r.returncode, 3)

    def test_g_max_fail_streak_stops_the_loop(self):
        self.set_state(plan=[{"serial": "nope"}])
        r = self.run_loop("--rounds", "10", "--max-fail-streak", "2",
                          "--serial", self.serial_file())
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.calls().count("FELCPUX"), 2)
        self.assertIn("2 failed rounds in a row", r.stdout)

    def test_g2_streak_resets_after_an_ok_round(self):
        self.set_state(plan=[{"serial": "x"}, {"serial": "x"}, {"serial": INIT_LOG},
                             {"serial": "x"}, {"serial": "x"}, {"serial": INIT_LOG}])
        r = self.run_loop("--rounds", "6", "--max-fail-streak", "3",
                          "--serial", self.serial_file())
        self.assertEqual(len(self.rows()), 6, r.stdout)
        self.assertEqual(r.returncode, 1)

    def test_h_stale_logbuf_is_not_trusted(self):
        # the clear does not take: the readback still shows an old banner
        self.set_state(clear_works=False, logbuf="Linux version old\nRun /init as init\n",
                       plan=[{"logbuf": "Linux version old\nRun /init as init\n"}])
        r = self.run_loop("--rounds", "1")           # no serial port: logbuf mode
        x = self.rows()[0]
        self.assertFalse(x["logbuf_cleared"])
        self.assertFalse(x["logbuf_init"])
        self.assertEqual(x["result"], "no-init", r.stdout)

    def test_i_felcpux_fail(self):
        self.set_state(plan=[{"rc": 1, "no_start_add": True,
                              "message": ">>> FEL never appeared. Check xfel"}])
        r = self.run_loop("--rounds", "1", "--serial", self.serial_file())
        self.assertEqual(r.returncode, 1)
        x = self.rows()[0]
        self.assertEqual(x["result"], "felcpux-fail")
        self.assertEqual(x["felcpux_rc"], 1)
        self.assertFalse(x["start_add_ok"])
        self.assertIn("FEL never appeared", x["last_line"])

    def test_i2_logbuf_not_read_when_felcpux_died_before_ddr(self):
        self.set_state(plan=[{"rc": 1, "no_start_add": True, "logbuf": INIT_LOG,
                              "message": ">>> FEL never appeared"}])
        r = self.run_loop("--rounds", "1")           # logbuf mode
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        x = self.rows()[0]
        self.assertEqual(x["result"], "felcpux-fail")
        self.assertFalse(x["start_add_ok"])
        self.assertFalse(x["logbuf_init"])
        calls = self.calls()
        self.assertEqual(self.dram_calls(calls[calls.index("FELCPUX"):]), [])
        self.assertFalse(os.path.exists(x["logbuf"]))

    def test_k_nonzero_rc_beats_init_in_the_serial_log(self):
        self.set_state(plan=[{"rc": 3, "serial": INIT_LOG}])
        r = self.run_loop("--rounds", "1", "--serial", self.serial_file())
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        x = self.rows()[0]
        self.assertTrue(x["serial_init"])
        self.assertEqual(x["result"], "felcpux-fail")

    def test_k2_hang_beats_init_in_the_serial_log(self):
        self.set_state(plan=[{"sleep": 300, "serial": INIT_LOG}])
        r = self.run_loop("--rounds", "1", "--round-timeout", "2",
                          "--serial", self.serial_file())
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        x = self.rows()[0]
        self.assertTrue(x["serial_init"])
        self.assertEqual(x["result"], "hang")

    def test_k3_always_reset_that_never_returns_and_no_adb_is_no_fel(self):
        self.set_state(reset_to_fel=False, adb=False, plan=[{"serial": INIT_LOG}])
        r = self.run_loop("--rounds", "3", "--clean-reset", "always",
                          "--serial", self.serial_file())
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["result"], "no-fel")
        self.assertEqual(rows[0]["clean_reset"], "1a-failed")
        self.assertNotIn("FELCPUX", self.calls())

    def test_k4_boot_wait_is_really_waited(self):
        # the log_buf only shows Run /init 1.5 s after felcpux finished
        self.set_state(plan=[{"logbuf": INIT_LOG, "logbuf_delay": 1.5}])
        r = self.run_loop("--rounds", "1", "--boot-wait", "0")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.rows()[0]["result"], "no-init")
        shutil.rmtree(self.out)
        self.set_state(plan=[{"logbuf": INIT_LOG, "logbuf_delay": 1.5}])
        t0 = time.time()
        r = self.run_loop("--rounds", "1", "--boot-wait", "3")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.rows()[0]["result"], "ok")
        self.assertGreaterEqual(time.time() - t0, 3)

    def test_l_flag_left_set_is_cleared_on_exit(self):
        self.set_state(mem={"0x4a0001d0": 0x429B0001}, plan=[{"serial": INIT_LOG}])
        r = self.run_loop("--rounds", "1", "--clean-reset", "never",
                          "--serial", self.serial_file())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state()["mem"]["0x4a0001d0"], 0x429B0000)
        self.assertIn("cleared on exit", r.stdout)
        self.assertNotIn("warning", r.stdout)

    def test_l2_flag_that_stays_set_gives_a_warning(self):
        self.set_state(flag_sticky=True, plan=[{"serial": INIT_LOG}])
        r = self.run_loop("--rounds", "1", "--serial", self.serial_file())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("warning: boot flag still reads 0x429b0001 after clearing", r.stdout)

    def test_l4_flag_not_cleared_skips_the_dram_read(self):
        # A stuck boot flag means a SoC reset mid-boot lands in FEL with DRAM
        # uninitialised; the post-felcpux __log_buf read must not happen then.
        self.set_state(flag_sticky=True, plan=[{"serial": INIT_LOG}])
        r = self.run_loop("--rounds", "1", "--clean-reset", "always",
                          "--serial", self.serial_file())
        x = self.rows()[0]
        self.assertTrue(any("skipping the __log_buf read" in w for w in x["warnings"]),
                        x["warnings"])
        after = self.calls()[self.calls().index("FELCPUX"):] if "FELCPUX" in self.calls() else []
        self.assertTrue(after, self.calls())
        self.assertFalse([c for c in after if c.split()[:2] == ["xfel", "read"]
                          or c.startswith("read ")], after)
        self.assertEqual(x["result"], "ok", r.stdout)

    def test_l3_failed_flag_write_is_a_warning_in_the_row(self):
        self.set_state(fail_write32=["0x4a0001d0"], plan=[{"serial": INIT_LOG}])
        r = self.run_loop("--rounds", "1", "--clean-reset", "always",
                          "--serial", self.serial_file())
        x = self.rows()[0]
        self.assertTrue(any("write32 0x4a0001d0 0x429b0001 failed" in w
                            for w in x["warnings"]), x["warnings"])
        self.assertIn("warning: write32 0x4a0001d0", r.stdout)

    def test_m_child_that_ignores_sigterm_is_killed_too(self):
        self.set_state(plan=[{"sleep": 300, "child_ignores_term": True}])
        r = self.run_loop("--rounds", "1", "--round-timeout", "2",
                          "--serial", self.serial_file())
        self.assertEqual(self.rows()[0]["result"], "hang", r.stdout)
        pids = self.pids("felcpux.pids")
        self.assertEqual(len(pids), 2)
        for pid in pids:
            self.assertTrue(wait_dead(pid), "pid %d survived SIGTERM + the group kill" % pid)

    def test_j_ctrl_c_cleans_up_and_prints_summary(self):
        self.set_state(mem={"0x4a0001d0": 0x429B0001},
                       plan=[{"serial": INIT_LOG}, {"sleep": 300, "spawn_child": True}])
        p = subprocess.Popen(self.argv("--rounds", "5"), env=self.env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            pidfile = os.path.join(self.tmp, "felcpux.pids")
            end = time.time() + 30
            while time.time() < end:    # wait until round 2's felcpux (and its child) run
                try:
                    if len(self.pids("felcpux.pids")) >= 3:
                        break
                except OSError:
                    pass
                time.sleep(0.1)
            self.assertTrue(os.path.exists(pidfile))
            p.send_signal(signal.SIGINT)
            out, _ = p.communicate(timeout=30)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        self.assertEqual(p.returncode, 130, out)
        self.assertIn("1/1 rounds ok", out)
        self.assertEqual(self.state()["mem"]["0x4a0001d0"], 0x429B0000)   # cleared on exit
        for pid in self.pids("felcpux.pids") + self.pids("socat.pids"):
            self.assertTrue(wait_dead(pid), "pid %d still alive" % pid)

    def interrupt(self, sig, ready, *extra):
        """Start a run, send sig once ready() holds, return (returncode, stdout)."""
        p = subprocess.Popen(self.argv("--serial", self.serial_file(), *extra), env=self.env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            end = time.time() + 30
            while not ready() and time.time() < end:
                time.sleep(0.02)
            self.assertTrue(ready(), self.calls())
            p.send_signal(sig)
            out, _ = p.communicate(timeout=30)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        return p.returncode, out

    def test_j2_sighup_clears_the_flag_and_kills_felcpux(self):
        self.set_state(mem={"0x4a0001d0": 0x429B0001}, plan=[{"sleep": 300}])
        rc, out = self.interrupt(signal.SIGHUP, lambda: os.path.exists(
            os.path.join(self.tmp, "felcpux.pids")) and self.pids("felcpux.pids"))
        self.assertEqual(rc, 130, out)
        self.assertEqual(self.state()["mem"]["0x4a0001d0"], 0x429B0000)
        for pid in self.pids("felcpux.pids"):
            self.assertTrue(wait_dead(pid), "pid %d still alive" % pid)

    def test_j3_interrupt_during_the_reset_waits_and_clears_the_flag(self):
        # the board needs 1 s to come back after `xfel reset`; Ctrl-C lands inside that
        self.set_state(reset_delay=1, plan=[{"serial": INIT_LOG}])
        rc, out = self.interrupt(signal.SIGINT, lambda: "reset" in self.calls()
                                 and not self.state().get("dram_init", True),
                                 "--clean-reset", "always")
        self.assertEqual(rc, 130, out)
        self.assertNotIn("FELCPUX", self.calls())
        self.assertEqual(self.state()["mem"]["0x4a0001d0"], 0x429B0000)

    def test_l5_unsure_flag_is_remembered_in_later_rounds(self):
        # r01 fails, r02 resets and cannot clear the flag, r03 does no reset
        self.set_state(flag_sticky=True, plan=[{"rc": 1}, {"serial": INIT_LOG}])
        self.run_loop("--rounds", "3", "--serial", self.serial_file())
        rows = self.rows()
        self.assertEqual([x["clean_reset"] for x in rows], ["none", "1a", "none"])
        self.assertTrue(any("skipping the __log_buf read" in w for w in rows[2]["warnings"]),
                        rows[2]["warnings"])

    def test_n_bad_option_is_a_setup_error(self):
        self.assertEqual(self.run_loop("--rounds", "x").returncode, 3)


class TestHelpers(unittest.TestCase):
    def test_log_buf_addr_from_system_map(self):
        with tempfile.TemporaryDirectory() as d:
            m = os.path.join(d, "System.map")
            with open(m, "w") as f:
                f.write("c063d0b4 b __log_buf\nc0700000 b __log_buf_other\n")
            self.assertEqual(fel_loop.parse_log_buf_addr(m), (0x80A3D0B4, None))
            with open(m, "w") as f:
                f.write("c0700010 b __log_buf\n")
            self.assertEqual(fel_loop.parse_log_buf_addr(m)[0], 0x80B00010)

    def test_log_buf_addr_fallback_warns(self):
        with tempfile.TemporaryDirectory() as d:
            addr, warn = fel_loop.parse_log_buf_addr(os.path.join(d, "missing"))
            self.assertEqual(addr, 0x80A3D0B4)
            self.assertIn("warning", warn)
            m = os.path.join(d, "System.map")
            with open(m, "w") as f:
                f.write("c0000000 T _start\n")
            addr, warn = fel_loop.parse_log_buf_addr(m)
            self.assertEqual(addr, 0x80A3D0B4)
            self.assertIn("no __log_buf", warn)

    def test_text_helpers(self):
        self.assertEqual(fel_loop.last_text_line(b"a\n\nlast line \x00\n\n"), "last line")
        self.assertEqual(fel_loop.last_readable_string(b"\0\0hello world\0\x01ab\0tail end\0\0"),
                         "tail end")


class TestSystemMapOnTheCommandLine(LoopTestBase):
    def test_other_log_buf_address_is_used(self):
        with open(self.map, "w") as f:
            f.write("c0700000 b __log_buf\n")
        self.set_state(plan=[{"serial": INIT_LOG}])
        r = self.run_loop("--rounds", "1")           # logbuf mode: it clears __log_buf
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("__log_buf=0x80b00000", r.stdout)
        self.assertTrue(any(c.startswith("write 0x80b00000 ") for c in self.calls()))

    def test_missing_map_warns_and_uses_default(self):
        os.unlink(self.map)
        self.set_state(plan=[{"serial": INIT_LOG}])
        r = self.run_loop("--rounds", "1")           # logbuf mode: it clears __log_buf
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("warning", r.stdout)
        self.assertTrue(any(c.startswith("write %s " % LOGBUF) for c in self.calls()))


if __name__ == "__main__":
    unittest.main()
