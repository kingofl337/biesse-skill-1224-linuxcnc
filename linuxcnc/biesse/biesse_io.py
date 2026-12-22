#!/usr/bin/env python3
# Biesse Skill 1224 - machine I/O on the CANopen bus (Biesse channel CH0, joined to can0), READ-ONLY.
#
# Polls the DS401 input modules with SDO reads (object 0x6000 digital inputs, 0x6401 analog) about
# 10 times a second and publishes them as io.* HAL pins. It never writes to any module and sends
# no NMT, so the SMC valve interfaces (nodes 11, 13) keep their outputs off.
#
#   HAL:  loadusr -Wn io python3 biesse_io.py
#   test: python3 biesse_io.py --test
#
# Names follow the schematic I/O lists (sheets 10005-10008). Node 8 is a "P75" that replaced the
# PE71 drawn at node 10; its bit names are the PE71's and still need checking.
import socket
import struct
import sys
import time

IFACE = "can0"
PERIOD = 0.1
TIMEOUT = 0.05

# node: (description, [(object, subindex, pin prefix)], {pin name: (byte index, bit)})
MODULES = {
    3: ("AL4 A13 CC201", [(0x6000, 1)], {
        "spindle-collet-locked": (0, 0),     # I.176 +E-SU1S1
        # CR1 tool magazine: REMOVED from the machine (2026-12-22, a table ATC is planned) - the three
        # magazine pins below read whatever the unconnected inputs show
        "magazine-home": (0, 1),             # I.177 +E-CR1S1 reset CR1 axis
        "magazine-tool-present": (0, 2),     # I.178 +D-CR1S3
        "magazine-cover-open": (0, 3),       # I.179 +E-CR1S13
        "boring-unit-up": (0, 6),            # I.182 +E-SB1S21
        "boring-unit-down": (0, 7),          # I.183 +E-SB1S22
    }),
    4: ("AL4 A14 CC201", [(0x6000, 1)], {
        # suction box: REMOVED from the machine (2026-12-22) - these two pins are meaningless
        "suction-box-step": (0, 0),          # I.192 +E-SA1S16
        "suction-box-up": (0, 1),            # I.193 +E-SA1S15
        "presser": (0, 7),                   # I.199 +E-SA1S30
    }),
    5: ("AL4 A15 CC201", [(0x6000, 1)], {
        # panel ejector / LH loading supports: REMOVED from the machine (2026-12-22) - meaningless pins
        "ejector1-low": (0, 0),              # I.208 +D-BH1S11 panel ejector arm 1st stroke
        "ejector1-high": (0, 1),             # I.209 +D-BH1S12
        "ejector2-low": (0, 2),              # I.210 +D-BH1S15 2nd stroke
        "ejector2-high": (0, 3),             # I.211 +D-BH1S16
        "suction-cup-high": (0, 4),          # I.212 +D-BH1S201
        "vacuum-ok": (0, 5),                 # I.213 +D-BH1S241
    }),
    8: ("P75 spindle head", [(0x6000, 1), (0x6000, 2)], {
        "spindle-locked": (0, 0),            # I.592 (PE71 list)
        "spindle-thermal": (0, 1),           # I.593
        "spindle-fan": (0, 2),               # I.594
        "spindle-locked-present": (0, 4),    # I.596
        "spindle-released": (0, 5),          # I.597
    }),
}
ANALOG = {8: [(0x6401, 1, "analog-0"), (0x6401, 2, "analog-1")]}


class Sdo:
    def __init__(self, iface=IFACE):
        self.s = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        filters = b"".join(struct.pack("=II", 0x580 + n, 0x7FF) for n in MODULES)
        self.s.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_FILTER, filters)
        self.s.bind((iface,))
        self.s.settimeout(TIMEOUT)

    def read(self, node, index, sub, signed=False):
        self.s.send(struct.pack("=IB3x8s", 0x600 + node, 8,
                                bytes([0x40, index & 0xFF, index >> 8, sub, 0, 0, 0, 0])))
        while True:
            can_id, dlc, d = struct.unpack("=IB3x8s", self.s.recv(16))
            if can_id & 0x7FF == 0x580 + node and d[1] | (d[2] << 8) == index and d[3] == sub:
                break
        if d[0] == 0x80 or d[0] & 0xE2 != 0x42:
            raise ValueError("node %d 0x%04X:%d: %s" % (node, index, sub, d.hex()))
        n = 4 - ((d[0] >> 2) & 3) if d[0] & 1 else 4
        return int.from_bytes(d[4:4 + n], "little", signed=signed)


def poll_node(sdo, node):
    _, objects, _ = MODULES[node]
    raw = 0
    for i, (index, sub) in enumerate(objects):
        raw |= sdo.read(node, index, sub) << (8 * i)
    analog = {name: sdo.read(node, index, sub, signed=True) for index, sub, name in ANALOG.get(node, [])}
    return raw, analog


def run_test():
    sdo = Sdo()
    while True:
        for node, (desc, _, bits) in MODULES.items():
            try:
                raw, analog = poll_node(sdo, node)
                on = [name for name, (byte, bit) in bits.items() if raw >> (8 * byte + bit) & 1]
                print("node %d %-18s raw 0x%04X  %s %s" % (node, desc, raw, on, analog or ""))
            except (socket.timeout, OSError, ValueError) as e:
                print("node %d %-18s offline (%s)" % (node, desc, e))
        print()
        time.sleep(1)


def run_hal():
    import hal
    h = hal.component("io")
    for node, (_, _, bits) in MODULES.items():
        h.newpin("n%d.online" % node, hal.HAL_BIT, hal.HAL_OUT)
        h.newpin("n%d.raw" % node, hal.HAL_U32, hal.HAL_OUT)
        for name in bits:
            h.newpin(name, hal.HAL_BIT, hal.HAL_OUT)
        for _, _, name in ANALOG.get(node, []):
            h.newpin("n%d.%s" % (node, name), hal.HAL_S32, hal.HAL_OUT)
    h.newpin("online", hal.HAL_BIT, hal.HAL_OUT)
    h.newpin("error-count", hal.HAL_U32, hal.HAL_OUT)
    h.ready()
    print("io: monitoring nodes %s on %s (read-only)" % (sorted(MODULES), IFACE), flush=True)
    sdo = None
    errors = 0
    try:
        while True:
            t0 = time.monotonic()
            all_ok = True
            try:
                if sdo is None:
                    sdo = Sdo()
            except OSError:
                sdo = None
                all_ok = False
            for node, (_, _, bits) in MODULES.items():
                if sdo is None:
                    h["n%d.online" % node] = False
                    continue
                try:
                    raw, analog = poll_node(sdo, node)
                    h["n%d.raw" % node] = raw
                    for name, (byte, bit) in bits.items():
                        h[name] = bool(raw >> (8 * byte + bit) & 1)
                    for name, value in analog.items():
                        h["n%d.%s" % (node, name)] = value
                    h["n%d.online" % node] = True
                except (socket.timeout, OSError, ValueError):
                    errors += 1
                    h["error-count"] = errors
                    h["n%d.online" % node] = False
                    all_ok = False
            h["online"] = all_ok
            if sdo is None:
                time.sleep(1)
            time.sleep(max(0.0, PERIOD - (time.monotonic() - t0)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    if "--test" in sys.argv:
        run_test()
    else:
        run_hal()
