#!/usr/bin/env python3
# Biesse Skill 1224 - spindle VFD monitor (Bonfiglioli ACT401 + CM-CAN, CANopen node 91, 500 kbit/s).
#
# READ-ONLY: polls the drive with CANopen SDO uploads (reads) about 5 times a second and
# publishes the values as HAL pins. It never writes to the drive, never sends NMT, and
# cannot start, stop or change the spindle. can0 must be up (sudo ip link set can0 up type
# can bitrate 500000). If the bus or drive is missing, vfd.online goes FALSE and it retries.
#
#   HAL:   loadusr -Wn vfd python3 biesse_vfd.py        (component name "vfd")
#   test:  python3 biesse_vfd.py --test                 (prints values, no HAL)
#
# Values: Bonfiglioli parameters are read as SDO index 0x2000 + parameter number, with their
# decimal places multiplied in (17.35 -> 1735). Scales below are from the ACTIVE manuals and
# still need checking against the keypad with the spindle running.
import socket
import struct
import sys
import time

IFACE = "can0"
NODE = 91
PERIOD = 0.2            # s between polling rounds
TIMEOUT = 0.05          # s per SDO reply (the drive answers in ~3 ms)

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


class Sdo:
    """CANopen SDO client limited to expedited reads (upload)."""

    def __init__(self, node=NODE, iface=IFACE):
        self.node = node
        self.s = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        # only the drive's SDO replies
        self.s.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_FILTER,
                          struct.pack("=II", 0x580 + node, 0x7FF))
        self.s.bind((iface,))
        self.s.settimeout(TIMEOUT)

    def read(self, index, sub=0):
        self.s.send(struct.pack("=IB3x8s", 0x600 + self.node, 8,
                                bytes([0x40, index & 0xFF, index >> 8, sub, 0, 0, 0, 0])))
        while True:
            can_id, dlc, data = struct.unpack("=IB3x8s", self.s.recv(16))
            if data[1] | (data[2] << 8) == index and data[3] == sub:
                break
        cmd = data[0]
        if cmd == 0x80 or cmd & 0xE2 != 0x42:
            raise ValueError("SDO abort or not expedited: %s" % data.hex())
        n = 4 - ((cmd >> 2) & 3) if cmd & 0x01 else 4
        return data[4:4 + n]


def poll(sdo):
    """One round of reads: {pin: value}. Raises socket.timeout/OSError if the drive is gone."""
    out = {}
    for name, index, sub, signed, scale, _ in VALUES:
        raw = int.from_bytes(sdo.read(index, sub), "little", signed=signed)
        out[name] = raw * scale
    return out


def decode(v):
    sw = int(v["statusword"])
    state = {0x40: "inhibit", 0x21: "ready", 0x23: "switched on", 0x27: "running",
             0x07: "quick stop", 0x08: "fault", 0x0F: "fault reaction"}
    key = sw & 0x6F if sw & 0x6F in (0x21, 0x23, 0x27, 0x07, 0x0F) else sw & 0x4F
    return {
        "state": state.get(key, "0x%02X" % (sw & 0xFF)),
        "running": key == 0x27,
        "fault": bool(sw & 0x08) or v["fault-code"] != 0,
        "warning": bool(sw & 0x80),
        "remote": bool(sw & 0x200),
        "at-speed": bool(sw & 0x400),
    }


def run_test():
    sdo = Sdo()
    while True:
        try:
            v = poll(sdo)
            d = decode(v)
            print("%-10s rpm %6.0f  cmd %6.0f  %6.2f Hz  %5.1f A  %5.1f V  %5.1f kW  %6.1f Nm  "
                  "DC %5.1f V  fault %d  warn 0x%04X  in 0x%02X  ds %d" % (
                      d["state"], v["speed-rpm"], v["speed-cmd"], v["frequency"], v["current"],
                      v["voltage"], v["power"], v["torque"], v["dc-bus"], v["fault-code"],
                      v["warnings"], v["inputs"], v["data-set"]))
        except (socket.timeout, OSError, ValueError) as e:
            print("offline:", e)
            time.sleep(1)
            sdo = Sdo()
        time.sleep(1)


def run_hal():
    import hal
    h = hal.component("vfd")
    for name, *_, kind in VALUES:
        h.newpin(name, hal.HAL_FLOAT if kind == "float" else hal.HAL_U32, hal.HAL_OUT)
    for name in ("online", "running", "fault", "warning", "remote", "at-speed"):
        h.newpin(name, hal.HAL_BIT, hal.HAL_OUT)
    h.newpin("error-count", hal.HAL_U32, hal.HAL_OUT)
    h.ready()
    sdo = None
    errors = 0
    try:
        while True:
            try:
                if sdo is None:
                    sdo = Sdo()
                v = poll(sdo)
                for name, *_, kind in VALUES:
                    h[name] = v[name] if kind == "float" else int(v[name]) & 0xFFFFFFFF
                for k, b in decode(v).items():
                    if k != "state":
                        h[k] = b
                h["online"] = True
            except (socket.timeout, OSError, ValueError):
                errors += 1
                h["error-count"] = errors
                h["online"] = False
                h["running"] = False
                if sdo is not None:
                    sdo.s.close()
                sdo = None
                time.sleep(1)
            time.sleep(PERIOD)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    if "--test" in sys.argv:
        run_test()
    else:
        run_hal()
