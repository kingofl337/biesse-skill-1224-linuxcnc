#!/usr/bin/env python3
# Biesse Skill 1224 - spindle VFD over CANopen (Bonfiglioli ACT401 + CM-CAN, node 91, 500 kbit/s).
#
# Two modes:
#   monitor (default): READ-ONLY. Polls the drive with SDO reads and publishes vfd.* pins
#       (speed, current, voltage, power, torque, DC bus, state, fault). Never writes.
#   control (--control): also runs the spindle from LinuxCNC:
#       start-up: heartbeat watchdog 0x1016, P388 bus-loss quick stop, data set P414, ramps P420/P421
#                 (each written only if different, and logged);
#       every 50 ms: heartbeat 0x701, controlword 0x6040 + target rpm 0x6042 from the vfd.* inputs;
#       M3 -> 0x06/0x07/0x0F + rpm, M5 / machine off -> 0x07 (stop on the drive's ramp, P392 = 2).
#       Reverse is never commanded. If LinuxCNC or the bus dies, the drive quick-stops by itself
#       (heartbeat 500 ms, P388 = 3).
#   HAL:  loadusr -Wn vfd python3 biesse_vfd.py [--control]
#   test: python3 biesse_vfd.py --test      (monitor values printed, no HAL)
#
# Settings come from the INI section [SPINDLE_VFD] (LinuxCNC passes INI_FILE_NAME), with defaults below.
# Drive E-stop is hardware: the safety relay drops the drive's mains contactor and S2IND.
import os
import socket
import struct
import sys
import time

DEFAULTS = {"IFACE": "can0", "NODE": 91, "HEARTBEAT_NODE": 1, "HEARTBEAT_MS": 500,
            "DATA_SET": 3, "ACCEL": 40.0, "DECEL": 40.0, "BUS_LOSS": 3, "MAX_RPM": 18000,
            "AT_SPEED_PCT": 3.0, "AT_SPEED_MIN_RPM": 100}
PERIOD = 0.05           # control loop, s
HEARTBEAT_PERIOD = 0.1  # s
TIMEOUT = 0.05          # s per SDO reply (the drive answers in ~3 ms)
FAULT_LOCKOUT = 16.0    # s: the drive accepts a fault reset 15 s after the fault

# (pin name, SDO index, subindex, signed, scale, hal type)
VALUES = (
    ("speed-rpm",   0x6044, 0, True,  1.0,   "float"),   # vl control effort, rpm
    ("speed-cmd",   0x6043, 0, True,  1.0,   "float"),   # vl velocity demand after ramp, rpm
    ("frequency",   0x2000 + 241, 0, True, 0.01, "float"),  # P241 actual frequency, Hz
    ("current",     0x2000 + 211, 0, False, 0.1, "float"),  # P211 rms current, A
    ("voltage",     0x2000 + 212, 0, False, 0.1, "float"),  # P212 output voltage, V
    ("power",       0x2000 + 213, 0, True, 0.1,  "float"),  # P213 active power, kW
    ("torque",      0x2000 + 224, 0, True, 0.1,  "float"),  # P224 torque, Nm
    ("dc-bus",      0x2000 + 222, 0, False, 0.1, "float"),  # P222 DC link voltage, V
    ("statusword",  0x6041, 0, False, 1,     "u32"),
    ("fault-code",  0x2000 + 260, 0, False, 1, "u32"),      # P260 current error
    ("warnings",    0x2000 + 270, 0, False, 1, "u32"),      # P270 warning bits
    ("inputs",      0x2000 + 250, 0, False, 1, "u32"),      # P250 digital inputs
    ("data-set",    0x2000 + 249, 0, False, 1, "u32"),      # P249 active data set
)
FAST = ("statusword", "speed-rpm")      # read every control cycle; the rest round-robin


def settings():
    cfg = dict(DEFAULTS)
    ini_file = os.environ.get("INI_FILE_NAME")
    if ini_file:
        import linuxcnc
        ini = linuxcnc.ini(ini_file)
        for key, default in DEFAULTS.items():
            value = ini.find("SPINDLE_VFD", key)
            if value is not None:
                cfg[key] = type(default)(float(value)) if not isinstance(default, str) else value
        # without its own MAX_RPM, use the spindle's limit
        max_rpm = ini.find("SPINDLE_0", "MAX_FORWARD_VELOCITY")
        if max_rpm and ini.find("SPINDLE_VFD", "MAX_RPM") is None:
            cfg["MAX_RPM"] = int(float(max_rpm))
    return cfg


class Sdo:
    """Minimal CANopen SDO client: expedited reads and writes."""

    def __init__(self, node, iface):
        self.node = node
        self.s = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        # only the drive's SDO replies
        self.s.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_FILTER,
                          struct.pack("=II", 0x580 + node, 0x7FF))
        self.s.bind((iface,))
        self.s.settimeout(TIMEOUT)

    def send(self, cob, data):
        self.s.send(struct.pack("=IB3x8s", cob, len(data), bytes(data).ljust(8, b"\0")))

    def _reply(self, index, sub):
        while True:
            can_id, dlc, data = struct.unpack("=IB3x8s", self.s.recv(16))
            if data[1] | (data[2] << 8) == index and data[3] == sub:
                return data

    def read(self, index, sub=0, signed=False):
        self.send(0x600 + self.node, [0x40, index & 0xFF, index >> 8, sub])
        data = self._reply(index, sub)
        cmd = data[0]
        if cmd == 0x80 or cmd & 0xE2 != 0x42:
            raise ValueError("SDO read 0x%04X:%d aborted: %s" % (index, sub, data.hex()))
        n = 4 - ((cmd >> 2) & 3) if cmd & 0x01 else 4
        return int.from_bytes(data[4:4 + n], "little", signed=signed)

    def write(self, index, sub, value, size):
        cmd = {1: 0x2F, 2: 0x2B, 4: 0x23}[size]
        raw = (value & ((1 << (8 * size)) - 1)).to_bytes(4, "little")
        self.send(0x600 + self.node, [cmd, index & 0xFF, index >> 8, sub] + list(raw))
        data = self._reply(index, sub)
        if data[0] != 0x60:
            raise ValueError("SDO write 0x%04X:%d aborted: %s" % (index, sub, data.hex()))


def read_value(sdo, name):
    for pin, index, sub, signed, scale, _ in VALUES:
        if pin == name:
            return sdo.read(index, sub, signed) * scale
    raise KeyError(name)


def decode(sw, fault_code=0):
    state = {0x40: "inhibit", 0x21: "ready", 0x23: "switched on", 0x27: "running",
             0x07: "quick stop", 0x08: "fault", 0x0F: "fault reaction"}
    key = sw & 0x6F if sw & 0x6F in (0x21, 0x23, 0x27, 0x07, 0x0F) else sw & 0x4F
    return {
        "state": state.get(key, "0x%02X" % (sw & 0xFF)),
        "running": key == 0x27,
        "fault": bool(sw & 0x08) or fault_code != 0,
        "warning": bool(sw & 0x80),
        "remote": bool(sw & 0x200),
        "ref-reached": bool(sw & 0x400),
    }


def configure(sdo, cfg, log):
    """Start-up settings, each written only if different. Raises on failure."""
    def ensure(label, index, sub, want, size):
        have = sdo.read(index, sub)
        if have != want:
            sdo.write(index, sub, want, size)
            log("vfd: %s %d -> %d" % (label, have, sdo.read(index, sub)))
    ds = int(cfg["DATA_SET"])
    # parameter writes (and a data set change) can take the drive longer than a normal reply
    sdo.s.settimeout(1.0)
    try:
        ensure("heartbeat consumer 0x1016:1", 0x1016, 1,
               (int(cfg["HEARTBEAT_NODE"]) << 16) | int(cfg["HEARTBEAT_MS"]), 4)
        ensure("P388 CAN error behaviour", 0x2000 + 388, 0, int(cfg["BUS_LOSS"]), 2)
        ensure("P414 data set selection", 0x2000 + 414, 0, ds, 2)
        # speed from the CANopen target velocity (reference line value) only, not the drive's
        # internal reference channel (Biesse had 1 = internal: fixed frequency 1 = 0 Hz)
        ensure("P434 ramp set-point (ds%d)" % ds, 0x2000 + 434, ds, 2, 2)
        ensure("P420 acceleration (ds%d, 0.01 Hz/s)" % ds, 0x2000 + 420, ds, int(round(cfg["ACCEL"] * 100)), 4)
        ensure("P421 deceleration (ds%d, 0.01 Hz/s)" % ds, 0x2000 + 421, ds, int(round(cfg["DECEL"] * 100)), 4)
    finally:
        sdo.s.settimeout(TIMEOUT)
    log("vfd: start-up settings OK (heartbeat %d ms, bus loss %d, data set %d, ramps %.0f/%.0f Hz/s)" % (
        cfg["HEARTBEAT_MS"], cfg["BUS_LOSS"], ds, cfg["ACCEL"], cfg["DECEL"]))


class Controller:
    """DS402 state machine for velocity mode, simplified to what a spindle needs."""

    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self.last_cw = None
        self.last_rpm = None
        self.last_write = 0.0
        self.fault_since = None
        self.prev_request = False

    def step(self, sdo, sw, fault_code, enable, run, rpm):
        st = decode(sw, fault_code)
        now = time.monotonic()
        request = enable and run and rpm > 0
        # fault: reset on a new run request or machine-on, once the drive's lockout has passed
        if st["fault"]:
            if self.fault_since is None:
                self.fault_since = now
                self.log("vfd: drive fault (statusword 0x%04X, P260 %d)" % (sw, fault_code))
            if request and not self.prev_request and now - self.fault_since > FAULT_LOCKOUT:
                self.log("vfd: fault reset")
                sdo.write(0x6040, 0, 0x00, 2)
                sdo.write(0x6040, 0, 0x80, 2)
                self.last_cw = 0x80
            self.prev_request = request
            return
        self.fault_since = None
        self.prev_request = request
        if request:
            key = st["state"]
            cw = {"inhibit": 0x06, "ready": 0x07, "quick stop": 0x06}.get(key, 0x0F)
            target = int(min(rpm, self.cfg["MAX_RPM"]))
        else:
            cw = 0x07 if st["running"] or st["state"] == "switched on" else 0x06
            target = 0
        if target != self.last_rpm:
            sdo.write(0x6042, 0, target, 2)
            self.last_rpm = target
        if cw != self.last_cw or now - self.last_write > 1.0:
            sdo.write(0x6040, 0, cw, 2)
            self.last_cw = cw
            self.last_write = now


def run_test():
    cfg = settings()
    sdo = Sdo(cfg["NODE"], cfg["IFACE"])
    while True:
        try:
            v = {name: read_value(sdo, name) for name, *_ in VALUES}
            d = decode(int(v["statusword"]), int(v["fault-code"]))
            print("%-10s rpm %6.0f  cmd %6.0f  %6.2f Hz  %5.1f A  %5.1f V  %5.1f kW  %6.1f Nm  "
                  "DC %5.1f V  fault %d  warn 0x%04X  in 0x%02X  ds %d" % (
                      d["state"], v["speed-rpm"], v["speed-cmd"], v["frequency"], v["current"],
                      v["voltage"], v["power"], v["torque"], v["dc-bus"], v["fault-code"],
                      v["warnings"], v["inputs"], v["data-set"]))
        except (socket.timeout, OSError, ValueError) as e:
            print("offline:", e)
            time.sleep(1)
            sdo = Sdo(cfg["NODE"], cfg["IFACE"])
        time.sleep(1)


def run_hal(control):
    import hal
    cfg = settings()

    def log(text):
        print(text, flush=True)

    h = hal.component("vfd")
    for name, *_, kind in VALUES:
        h.newpin(name, hal.HAL_FLOAT if kind == "float" else hal.HAL_U32, hal.HAL_OUT)
    for name in ("online", "running", "fault", "warning", "remote", "at-speed", "alarm"):
        h.newpin(name, hal.HAL_BIT, hal.HAL_OUT)
    h.newpin("speed-fb-rps", hal.HAL_FLOAT, hal.HAL_OUT)     # -> spindle.0.speed-in
    h.newpin("error-count", hal.HAL_U32, hal.HAL_OUT)
    h.newpin("control", hal.HAL_BIT, hal.HAL_OUT)
    h.newpin("enable", hal.HAL_BIT, hal.HAL_IN)              # machine on (motion enabled)
    h.newpin("spindle-on", hal.HAL_BIT, hal.HAL_IN)          # spindle.0.on
    h.newpin("speed-cmd-rpm", hal.HAL_FLOAT, hal.HAL_IN)     # spindle.0.speed-out-abs
    h["control"] = control
    h.ready()
    log("vfd: %s mode, node %d on %s, data set %d, max %d rpm" % (
        "CONTROL" if control else "monitor (read-only)", cfg["NODE"], cfg["IFACE"],
        cfg["DATA_SET"], cfg["MAX_RPM"]))

    sdo = None
    ctrl = Controller(cfg, log)
    configured = False
    errors = 0
    slow = [n for n, *_ in VALUES if n not in FAST]
    slow_i = 0
    last_hb = 0.0
    try:
        while True:
            t0 = time.monotonic()
            try:
                if sdo is None:
                    sdo = Sdo(cfg["NODE"], cfg["IFACE"])
                if control and t0 - last_hb >= HEARTBEAT_PERIOD:
                    sdo.send(0x700 + int(cfg["HEARTBEAT_NODE"]), [0x05])
                    last_hb = t0
                if control and not configured:
                    configure(sdo, cfg, log)
                    configured = True
                for name in FAST:
                    h[name] = read_value(sdo, name)
                name = slow[slow_i]
                slow_i = (slow_i + 1) % len(slow)
                kind = [k for n, *_, k in VALUES if n == name][0]
                value = read_value(sdo, name)
                h[name] = value if kind == "float" else int(value) & 0xFFFFFFFF
                sw = int(h["statusword"])
                st = decode(sw, int(h["fault-code"]))
                for k in ("running", "fault", "warning", "remote"):
                    h[k] = st[k]
                h["speed-fb-rps"] = h["speed-rpm"] / 60.0
                h["online"] = True
                rpm = max(0.0, h["speed-cmd-rpm"])
                if control:
                    ctrl.step(sdo, sw, int(h["fault-code"]), h["enable"], h["spindle-on"], rpm)
                on = h["spindle-on"] and rpm > 0
                tol = max(cfg["AT_SPEED_MIN_RPM"], rpm * cfg["AT_SPEED_PCT"] / 100.0)
                h["at-speed"] = (not on) or (st["running"] and abs(h["speed-rpm"] - min(rpm, cfg["MAX_RPM"])) <= tol)
                h["alarm"] = control and st["fault"]
            except (socket.timeout, OSError, ValueError) as e:
                errors += 1
                h["error-count"] = errors
                h["online"] = False
                h["running"] = False
                # losing the drive while the spindle should run stops LinuxCNC
                h["alarm"] = control and h["spindle-on"]
                h["at-speed"] = not h["spindle-on"]
                if errors % 50 == 1:
                    log("vfd: communication error: %s" % e)
                if sdo is not None:
                    sdo.s.close()
                sdo = None
                configured = False
                ctrl.last_cw = ctrl.last_rpm = None
                time.sleep(0.5)
            time.sleep(max(0.0, PERIOD - (time.monotonic() - t0)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    if "--test" in sys.argv:
        run_test()
    else:
        run_hal("--control" in sys.argv)
