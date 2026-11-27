#!/usr/bin/env python3
"""Run scripts/felcpux.py over and over and record, per round, whether Linux reached init.

Why this exists:
  A single `make boot` tells you one boot worked. Intermittent failures (the A27 hanging,
  the stub printing and OpenSBI going silent) only show up over many rounds, and after
  a failed round the board is often in a junk state. So each round here
    1. makes sure the board is in FEL (it usually still is, since the E907 stays in FEL
       while the A27 runs Linux; if the board fell back to the stock Tina, `adb shell
       reboot efex` brings it back),
    2. optionally resets the whole SoC through the boot-flag register (method "1a"),
    3. clears the kernel's __log_buf in DRAM so an old log cannot be mistaken for this one,
    4. runs felcpux.py,
    5. judges the round from the serial log and/or the __log_buf read back through xfel
       (it holds "Run /init" once Linux reached init, with or without a serial port).

DRAM rule: in FEL, DRAM must not be read or written before `xfel ddr` has run in this power
cycle (it wedges the E907). In serial mode this script never touches DRAM before felcpux
has run; in logbuf mode it runs `xfel ddr` itself (as felcpux.py does) before clearing.

Environment: XFEL, ADB (and SOCAT for the fake-pty mode) name the executables; V821_TOP
overrides the repo top level; V821_SERIAL is the default for --serial.

Exit status: 0 all rounds ok, 1 any round failed, 2 the board is not in FEL and cannot
be brought back (a human has to press FEL / replug), 3 setup error, 130 interrupted.
"""
import argparse
import datetime
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

# ---- board constants (same board as felcpux.py; change these and it is a different board)
BOOT_FLAG_ADDR = 0x4A0001D0     # a magic value with bit0 set makes the next reset stop in FEL
BOOT_FLAG_FEL = 0x429B0001
BOOT_FLAG_CLEAR = 0x429B0000
A27_ENTRY = 0x83F00000
APP_RESET = 0x42001094          # felcpux.py pushes the A27 back into reset through this
APP_RESET_A27 = 0x1C000000
LOGBUF_LEN = 0x20000
LOGBUF_DEFAULT = 0x80A3D0B4     # from System.map: c063d0b4 b __log_buf
VIRT_BASE = 0xC0000000          # kernel virtual base ...
PHYS_BASE = 0x80400000          # ... maps to this physical address
INIT_MARK = b"Run /init"
BOOT_MARK = b"Linux version"

EXIT_OK, EXIT_FAIL, EXIT_NOFEL, EXIT_SETUP, EXIT_INTR = 0, 1, 2, 3, 130

RESULTS = ("ok", "hang", "felcpux-fail", "no-init", "no-fel")

_cur_proc = None    # the felcpux Popen of the round in progress (for Ctrl-C)
_socat_proc = None


# ---- small helpers ----

def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def say(msg):
    try:
        print(msg, flush=True)
    except OSError:     # the terminal is gone (SIGHUP); the cleanup must still run
        pass


def tail_text(data, limit=200):
    return data[-limit:] if len(data) > limit else data


def last_text_line(data):
    """Last non-empty line of a byte string, control characters dropped."""
    for line in reversed(data.decode("utf-8", "replace").splitlines()):
        line = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", line).strip()
        if line:
            return line
    return ""


def last_readable_string(data):
    """Last run of 4+ printable ASCII characters in a binary blob (a __log_buf dump)."""
    runs = re.findall(rb"[\x20-\x7e]{4,}", data)
    return runs[-1].decode("ascii") if runs else ""


def parse_log_buf_addr(system_map):
    """Physical address of __log_buf from System.map, or (default, warning)."""
    try:
        with open(system_map, errors="replace") as f:
            for line in f:
                m = re.match(r"^([0-9a-fA-F]+)\s+\w\s+__log_buf\s*$", line)
                if m:
                    return int(m.group(1), 16) - VIRT_BASE + PHYS_BASE, None
        why = "no __log_buf symbol in %s" % system_map
    except OSError as exc:
        why = "cannot read %s (%s)" % (system_map, exc.strerror)
    return LOGBUF_DEFAULT, "warning: %s; using %#x" % (why, LOGBUF_DEFAULT)


# ---- external programs (every call has a timeout) ----

class Tools:
    def __init__(self, xfel, adb, poll):
        self.xfel_bin, self.adb_bin, self.poll = xfel, adb, poll
        self.flag_unsure = False    # we set the boot flag and have not read it back clear

    @staticmethod
    def _run(cmd, timeout):
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                               stdin=subprocess.DEVNULL)
            return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            return 124, "timeout after %ss" % timeout
        except OSError as exc:
            return 127, str(exc)

    def xfel(self, *a, timeout=15):
        return self._run([self.xfel_bin, *a], timeout)

    def adb(self, *a, timeout=15):
        return self._run([self.adb_bin, *a], timeout)

    def is_fel(self):
        rc, out = self.xfel("version", timeout=8)
        return rc == 0 and "V821" in out

    def wait_fel(self, limit):
        deadline = time.time() + limit
        while True:
            if self.is_fel():
                return True
            if time.time() >= deadline:
                return False
            time.sleep(self.poll)

    def adb_device(self):
        rc, out = self.adb("get-state", timeout=8)
        return rc == 0 and out.strip() == "device"

    def rd32(self, addr):
        rc, out = self.xfel("read32", hex(addr))
        for line in reversed(out.splitlines()):
            line = line.strip()
            if rc == 0 and line.startswith("0x"):
                return int(line, 16)
        return None

    def wr32(self, addr, val):
        return self.xfel("write32", hex(addr), hex(val))[0] == 0

    def ensure_fel(self, efex_wait):
        """Return "already", "adb-efex", or None when the board cannot be brought to FEL."""
        for attempt in range(2):
            if self.is_fel():
                return "adb-efex" if attempt else "already"
            if self.adb_device():
                self.adb("shell", "reboot", "efex")
                if self.wait_fel(efex_wait):
                    return "adb-efex"
            else:
                time.sleep(self.poll)
        return None

    def clear_flag(self, warnings):
        """Write the boot flag back to its clear value and read it back.

        A flag left at 0x429b0001 would make a later power cycle stop in FEL as well.
        On the real board the readback after the clear has bit0 == 0.
        """
        if not self.wr32(BOOT_FLAG_ADDR, BOOT_FLAG_CLEAR):
            warnings.append("write32 %#x %#x failed" % (BOOT_FLAG_ADDR, BOOT_FLAG_CLEAR))
        v = self.rd32(BOOT_FLAG_ADDR)
        if v is None:
            warnings.append("read32 %#x failed after clearing the boot flag" % BOOT_FLAG_ADDR)
            return None
        if v & 1:
            warnings.append("boot flag still reads %#x after clearing (bit0 set)" % v)
        else:
            self.flag_unsure = False
        return hex(v)

    def clean_reset(self, reset_wait, warnings):
        """Method 1a. Returns (came_back_to_fel, flag_readback_string)."""
        self.flag_unsure = True
        if not self.wr32(BOOT_FLAG_ADDR, BOOT_FLAG_FEL):
            warnings.append("write32 %#x %#x failed" % (BOOT_FLAG_ADDR, BOOT_FLAG_FEL))
        self.xfel("reset")
        time.sleep(self.poll)       # give the SoC time to actually drop off USB first
        if not self.wait_fel(reset_wait):
            return False, None
        return True, self.clear_flag(warnings)

    def init_dram(self, warnings):
        """What felcpux.py does before `xfel ddr`: push the A27 back into reset, then ddr.

        DRAM must never be read or written in FEL before `xfel ddr` has run in this power
        cycle: that wedges the E907 and the USB device drops off the bus.
        """
        v = self.rd32(APP_RESET)
        if v is None:
            warnings.append("read32 %#x failed, not touching DRAM" % APP_RESET)
            return False
        if not self.wr32(APP_RESET, v & ~APP_RESET_A27):
            warnings.append("write32 %#x failed, not touching DRAM" % APP_RESET)
            return False
        rc, out = self.xfel("ddr", timeout=180)
        if rc != 0:
            warnings.append("xfel ddr failed (rc=%d): %s" % (rc, out.strip()[-100:]))
            return False
        return True


# ---- process control ----

def kill_group(proc, grace=3.0):
    """Stop our own felcpux child and whatever it spawned (it leads its own session).

    The leader is only reaped after the final SIGKILL, so its pid still names our own
    process group and a stray pid reuse cannot make us signal somebody else's group.
    """
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    end = time.time() + grace
    while time.time() < end:
        # WNOWAIT: look at the leader without reaping it
        if os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
            break
        time.sleep(0.05)
    # The leader may be gone (or gone zombie) while a child ignored SIGTERM.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def stop_socat():
    global _socat_proc
    p, _socat_proc = _socat_proc, None
    if p is not None and p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


def start_socat(socat, outdir):
    """A pair of linked pseudo terminals; felcpux reads ptyA and sees nothing."""
    global _socat_proc
    a, b = os.path.join(outdir, "ptyA"), os.path.join(outdir, "ptyB")
    for p in (a, b):
        if os.path.lexists(p):
            os.unlink(p)
    err = open(os.path.join(outdir, "socat.log"), "wb")
    _socat_proc = subprocess.Popen(
        [socat, "-d", "-d", "pty,raw,echo=0,link=" + a, "pty,raw,echo=0,link=" + b],
        stdin=subprocess.DEVNULL, stdout=err, stderr=err)
    err.close()
    for _ in range(50):
        if os.path.exists(a):
            return a
        if _socat_proc.poll() is not None:
            break
        time.sleep(0.1)
    stop_socat()
    raise RuntimeError("socat did not create %s (see %s/socat.log)" % (a, outdir))


# ---- one round ----

def run_felcpux(args, serial_path, secs, log_path, out_path):
    """Run felcpux in its own session. Returns (rc, timed_out)."""
    global _cur_proc
    cmd = [sys.executable, args.felcpux, "--fw", args.fw, "--stub", args.stub,
           "--log", log_path, "--secs", "%g" % secs, "--fel-wait", "10",
           "--serial", serial_path]
    with open(out_path, "wb") as out:
        proc = _cur_proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out,
                                            stderr=subprocess.STDOUT,
                                            start_new_session=True)
        try:
            rc, timed_out = proc.wait(timeout=args.round_timeout), False
        except subprocess.TimeoutExpired:
            kill_group(proc)
            rc, timed_out = None, True
        except BaseException:       # Ctrl-C, SIGTERM, SIGHUP
            kill_group(proc)
            raise
        finally:
            _cur_proc = None
    return rc, timed_out


def clear_logbuf(tools, addr, zeros, scratch):
    """Zero __log_buf and read it back. True only if the readback has no old kernel banner."""
    if tools.xfel("write", hex(addr), zeros, timeout=60)[0] != 0:
        return False
    if tools.xfel("read", hex(addr), hex(LOGBUF_LEN), scratch, timeout=60)[0] != 0:
        return False
    try:
        with open(scratch, "rb") as f:
            return BOOT_MARK not in f.read()
    except OSError:
        return False


def read_file(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def do_round(n, args, tools, ctx, prev_result):
    """Returns the row dict that goes to rounds.jsonl."""
    out = args.out
    tag = "r%02d" % n
    paths = {"serial_log": os.path.join(out, tag + ".serial.log"),
             "felcpux_out": os.path.join(out, tag + ".felcpux.out"),
             "logbuf": os.path.join(out, tag + ".logbuf.bin")}
    row = {"round": n, "start": now_iso(), "end": None, "seconds": None, "fel_method": None,
           "clean_reset": "none", "flag_readback": None, "logbuf_cleared": None,
           "felcpux_rc": None, "start_add_ok": False, "serial_init": False,
           "logbuf_init": None, "result": None, "last_line": "", "warnings": [], **paths}
    warnings = row["warnings"]
    t0 = time.time()

    def finish(result, last=""):
        row["result"] = result
        row["last_line"] = tail_text(last)
        row["end"] = now_iso()
        row["seconds"] = round(time.time() - t0, 1)
        return row

    # 1. FEL
    row["fel_method"] = tools.ensure_fel(args.efex_wait)
    if row["fel_method"] is None:
        return finish("no-fel", "no FEL device and no adb device")

    # 2. clean SoC reset (method 1a)
    want_reset = (args.clean_reset == "always"
                  or (args.clean_reset == "on-fail" and prev_result not in (None, "ok")))
    if want_reset:
        back, flag = tools.clean_reset(args.reset_wait, warnings)
        row["flag_readback"] = flag
        if back:
            row["clean_reset"] = "1a"
        else:
            row["clean_reset"] = "1a-failed"
            if tools.ensure_fel(args.efex_wait) is None:
                return finish("no-fel", "SoC reset did not come back to FEL")
            row["flag_readback"] = tools.clear_flag(warnings)

    # 3. clear __log_buf. Only in logbuf mode, and only after `xfel ddr`: DRAM is not
    # initialised after a power cycle or a SoC reset, and touching it before that wedges
    # the E907. In serial mode nothing reads or writes DRAM until felcpux has run ddr.
    if ctx["mode"] == "logbuf":
        row["logbuf_cleared"] = (tools.init_dram(warnings)
                                 and clear_logbuf(tools, ctx["addr"], ctx["zeros"],
                                                  ctx["scratch"]))

    # 4. felcpux
    if ctx["mode"] == "logbuf" and ctx["pty"]:
        if _socat_proc is None or _socat_proc.poll() is not None:
            ctx["serial"] = start_socat(args.socat, out)
        secs = 1.0
    else:
        secs = args.secs
    rc, timed_out = run_felcpux(args, ctx["serial"], secs, paths["serial_log"],
                                paths["felcpux_out"])
    row["felcpux_rc"] = rc
    fout = read_file(paths["felcpux_out"])
    row["start_add_ok"] = re.search(rb"START_ADD readback: 0x0*83f00000", fout, re.I) is not None

    # 5. judge
    serial_log = read_file(paths["serial_log"])
    row["serial_init"] = INIT_MARK in serial_log
    # __log_buf is read only once felcpux got as far as its DRAM setup (START_ADD is
    # printed after `xfel ddr`); before that DRAM may be uninitialised.
    logbuf = b""
    # If this or an earlier round set the boot flag and could not confirm it was
    # cleared, a SoC reset during the boot lands back in FEL with DRAM uninitialised,
    # and reading DRAM there wedges the E907 (2026-11-27 on the real board).
    if tools.flag_unsure:
        warnings.append("boot flag not confirmed clear, skipping the __log_buf read")
    if row["start_add_ok"] and not tools.flag_unsure:
        if ctx["mode"] == "logbuf" and rc == 0 and not timed_out:
            time.sleep(args.boot_wait)
        if tools.xfel("read", hex(ctx["addr"]), hex(LOGBUF_LEN), paths["logbuf"],
                      timeout=60)[0] == 0:
            logbuf = read_file(paths["logbuf"])
    if ctx["mode"] == "logbuf":
        # A log we could not clear first may be the previous round's; do not trust it.
        row["logbuf_init"] = bool(row["logbuf_cleared"]) and INIT_MARK in logbuf
    # serial mode: the dump (if any) is only saved as r<NN>.logbuf.bin for diagnosis

    if timed_out:
        result = "hang"
    elif rc != 0:
        result = "felcpux-fail"
    elif row["serial_init"] or row["logbuf_init"]:
        result = "ok"
    else:
        result = "no-init"
    last = ""
    if result != "ok":
        cands = [last_text_line(serial_log), last_readable_string(logbuf),
                 last_text_line(fout)]
        if result == "felcpux-fail":
            cands.insert(0, cands.pop())
        last = next((c for c in cands if c), "")
    return finish(result, last)


def describe(row):
    s = ("[r%02d] %-12s fel=%s reset=%s rc=%s start_add=%s serial_init=%s logbuf_init=%s %ss"
         % (row["round"], row["result"], row["fel_method"], row["clean_reset"],
            row["felcpux_rc"], "ok" if row["start_add_ok"] else "no", row["serial_init"],
            row["logbuf_init"], row["seconds"]))
    if row["result"] != "ok" and row["last_line"]:
        s += "\n      last: " + row["last_line"]
    for w in row["warnings"]:
        s += "\n      warning: " + w
    return s


def print_summary(rows, planned):
    counts = {r: sum(1 for x in rows if x["result"] == r) for r in RESULTS}
    say("")
    say("=== %d/%d rounds ok (planned %d) ===" % (counts["ok"], len(rows), planned))
    say("    " + "  ".join("%s=%d" % (r, counts[r]) for r in RESULTS))


def final_flag_cleanup(tools, reset_wait):
    """Whatever happened, do not leave the boot flag set on a board that is in FEL.

    After an interrupted clean reset the board may still be re-enumerating, so when we
    set the flag ourselves, keep trying for reset_wait seconds.
    """
    try:
        deadline = time.time() + reset_wait
        v, warnings = None, []
        while True:
            if tools.is_fel():
                warnings = []
                v = tools.clear_flag(warnings)
            if not tools.flag_unsure or time.time() >= deadline:
                break
            time.sleep(tools.poll)
        if v is not None:
            say(">>> boot flag at %#x cleared on exit, reads back %s" % (BOOT_FLAG_ADDR, v))
        elif tools.flag_unsure:
            say("warning: the boot flag at %#x may still be set: the board did not come "
                "back to FEL" % BOOT_FLAG_ADDR)
        for w in warnings:
            say("warning: " + w)
    except BaseException as exc:    # never lose the summary over this
        say("warning: could not clear the boot flag on exit: %r" % (exc,))


# ---- main ----

class Parser(argparse.ArgumentParser):
    def error(self, message):       # argparse exits with 2, which means "no FEL" here
        self.print_usage(sys.stderr)
        self.exit(EXIT_SETUP, "error: %s\n" % message)


def on_signal(*_):
    """First SIGINT/SIGTERM/SIGHUP: unwind to the cleanup, which later ones cannot cut short."""
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) != signal.SIG_IGN:
            signal.signal(sig, lambda *_: None)
    raise KeyboardInterrupt


def parse_args(argv=None):
    top_default = os.environ.get("V821_TOP") or os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))
    p = Parser(description=__doc__,
               formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--rounds", type=int, default=10, help="number of boots (default 10)")
    p.add_argument("--secs", type=float, default=120.0, help="felcpux --secs (default 120)")
    p.add_argument("--top", default=top_default,
                   help="repo top level (default: $V821_TOP, else the parent of scripts/)")
    p.add_argument("--fw", help="fw_payload.bin (default: as in the Makefile, under --top)")
    p.add_argument("--stub", help="a27_stub.bin (default: as in the Makefile, under --top)")
    p.add_argument("--system-map", help="default <top>/build/kernel/System.map; __log_buf is "
                                        "looked up there")
    p.add_argument("--serial", default=os.environ.get("V821_SERIAL"),
                   help="serial device. Default: first /dev/ttyUSB*, then /dev/ttyACM*; "
                        "if none exists, a socat fake pty and __log_buf judging")
    p.add_argument("--serial-glob", default="/dev/ttyUSB*,/dev/ttyACM*",
                   help="comma-separated globs for the serial auto-detect")
    p.add_argument("--judge", choices=("auto", "serial", "logbuf"), default="auto",
                   help="where the verdict comes from (auto: serial if a port exists)")
    p.add_argument("--boot-wait", type=float, default=20.0,
                   help="logbuf mode: seconds to wait after felcpux (which ends after --secs "
                        "1 on the fake pty) before reading __log_buf; Linux needs this long "
                        "to reach init")
    p.add_argument("--out", help="default <top>/build/fel-loop/<YYYYmmdd-HHMMSS>/")
    p.add_argument("--max-fail-streak", type=int, default=3,
                   help="stop after this many failed rounds in a row (0 = never)")
    p.add_argument("--clean-reset", choices=("never", "on-fail", "always"), default="on-fail",
                   help="SoC reset through the boot flag before a round: never, after a "
                        "failed round (default), or every round")
    p.add_argument("--round-timeout", type=float,
                   help="kill felcpux after this many seconds, count it as hang "
                        "(default --secs + 600)")
    p.add_argument("--felcpux", help="default <top>/scripts/felcpux.py")
    p.add_argument("--efex-wait", type=float, default=30.0,
                   help="seconds to wait for FEL after `adb shell reboot efex`")
    p.add_argument("--reset-wait", type=float, default=15.0,
                   help="seconds to wait for FEL after the clean reset")
    p.add_argument("--poll", type=float, default=1.0, help="seconds between FEL checks")
    args = p.parse_args(argv)

    build = os.path.join(args.top, "build")
    args.fw = args.fw or os.path.join(
        build, "opensbi/build/platform/generic/firmware/fw_payload.bin")
    args.stub = args.stub or os.path.join(build, "a27_stub.bin")
    args.system_map = args.system_map or os.path.join(build, "kernel", "System.map")
    args.felcpux = args.felcpux or os.path.join(args.top, "scripts", "felcpux.py")
    args.out = args.out or os.path.join(
        build, "fel-loop", datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    if args.round_timeout is None:
        args.round_timeout = args.secs + 600
    args.socat = os.environ.get("SOCAT", "socat")
    return args


def setup_error(msg):
    print("error: " + msg, file=sys.stderr)
    return EXIT_SETUP


def main(argv=None):
    args = parse_args(argv)
    xfel = os.environ.get("XFEL", "xfel")
    adb = os.environ.get("ADB", "adb")
    if not shutil.which(xfel):
        return setup_error("xfel not found (set XFEL or put it on PATH)")
    for label, path in (("fw_payload", args.fw), ("a27_stub", args.stub)):
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            return setup_error("%s is missing or empty: %s (run make first)" % (label, path))
    if not os.path.isfile(args.felcpux):
        return setup_error("felcpux not found: " + args.felcpux)

    serial = args.serial
    if not serial:
        for g in args.serial_glob.split(","):
            found = sorted(glob.glob(g.strip()))
            if found:
                serial = found[0]
                break
    if args.judge == "serial" and not serial:
        return setup_error("--judge serial but no serial port found; pass --serial")
    mode = args.judge if args.judge != "auto" else ("serial" if serial else "logbuf")
    pty = not serial     # logbuf judging without a real port needs a fake one for felcpux
    if pty and not shutil.which(args.socat):
        return setup_error("no serial port and socat not found (set SOCAT or pass --serial)")

    os.makedirs(args.out, exist_ok=True)
    addr, warn = parse_log_buf_addr(args.system_map)
    if warn:
        say(warn)
    zeros = os.path.join(args.out, "zeros.bin")
    with open(zeros, "wb") as f:
        f.write(b"\0" * LOGBUF_LEN)
    ctx = {"addr": addr, "zeros": zeros, "scratch": os.path.join(args.out, "clear-check.bin"),
           "mode": mode, "pty": pty, "serial": serial}
    tools = Tools(xfel, adb, args.poll)
    say("fel-loop: %d rounds, judge=%s, serial=%s, __log_buf=%#x, out=%s"
        % (args.rounds, mode, serial or "(socat pty)", addr, args.out))

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) != signal.SIG_IGN:     # nohup keeps SIGHUP ignored
            signal.signal(sig, on_signal)
    rows, prev, streak, code = [], None, 0, None
    try:
        if pty:
            ctx["serial"] = start_socat(args.socat, args.out)
        with open(os.path.join(args.out, "rounds.jsonl"), "a") as jf:
            for n in range(1, args.rounds + 1):
                row = do_round(n, args, tools, ctx, prev)
                rows.append(row)
                jf.write(json.dumps(row) + "\n")
                jf.flush()
                say(describe(row))
                prev = row["result"]
                if prev == "no-fel":
                    say(">>> board is not in FEL and there is no adb device: press the FEL "
                        "key or replug USB, then rerun")
                    code = EXIT_NOFEL
                    break
                streak = 0 if prev == "ok" else streak + 1
                if args.max_fail_streak and streak >= args.max_fail_streak:
                    say(">>> %d failed rounds in a row, stopping" % streak)
                    break
    except KeyboardInterrupt:
        kill_group(_cur_proc)
        say("\n>>> interrupted")
        code = EXIT_INTR
    except RuntimeError as exc:
        return setup_error(str(exc))
    finally:
        kill_group(_cur_proc)
        stop_socat()
        final_flag_cleanup(tools, args.reset_wait)
    print_summary(rows, args.rounds)
    if code is None:
        code = EXIT_OK if rows and all(r["result"] == "ok" for r in rows) else EXIT_FAIL
    return code


if __name__ == "__main__":
    sys.exit(main())
