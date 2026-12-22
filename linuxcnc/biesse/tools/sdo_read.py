#!/usr/bin/env python3
# READ-ONLY CANopen SDO client for the spindle VFD (Bonfiglioli ACT401 + CM-CAN, node 91).
# Sends only SDO upload (read) requests; it cannot write anything to the drive.
# Uses Python's built-in socketcan support, no packages needed. can0 must be up (500 kbit/s).
#
#   sdo_read.py 0x1000            read one object (sub 0)
#   sdo_read.py 0x1018:1          index:sub
#   sdo_read.py --discover        read the standard list below
import socket
import struct
import sys

IFACE = "can0"
NODE = 91
TIMEOUT = 0.3

ABORTS = {0x06020000: "object does not exist", 0x06090011: "sub-index does not exist",
          0x06010001: "write-only", 0x08000000: "general error", 0x05040001: "bad command",
          0x06040041: "cannot be mapped", 0x08000020: "cannot be read now", 0x06090030: "value range"}


class Sdo:
    def __init__(self, node=NODE, iface=IFACE):
        self.node = node
        self.s = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        self.s.bind((iface,))
        self.s.settimeout(TIMEOUT)

    def _send(self, data):
        self.s.send(struct.pack("=IB3x8s", 0x600 + self.node, 8, bytes(data).ljust(8, b"\0")))

    def _recv(self):
        while True:
            frame = self.s.recv(16)
            can_id, dlc, data = struct.unpack("=IB3x8s", frame)
            if can_id & 0x7FF == 0x580 + self.node:
                return data

    def read(self, index, sub=0):
        """Returns bytes, or raises RuntimeError(abort text)."""
        self._send([0x40, index & 0xFF, index >> 8, sub])
        while True:       # skip late replies to earlier requests
            r = self._recv()
            if r[1] | (r[2] << 8) == index and r[3] == sub:
                break
        cmd = r[0]
        if cmd == 0x80:
            code = struct.unpack("<I", r[4:8])[0]
            raise RuntimeError("abort 0x%08X %s" % (code, ABORTS.get(code, "")))
        if cmd & 0xE0 != 0x40:
            raise RuntimeError("unexpected reply %s" % r.hex())
        if cmd & 0x02:                                  # expedited
            n = 4 - ((cmd >> 2) & 3) if cmd & 0x01 else 4
            return r[4:4 + n]
        # segmented upload
        out, toggle = b"", 0
        while True:
            self._send([0x60 | toggle])
            seg = self._recv()
            if seg[0] == 0x80:
                raise RuntimeError("abort during segmented read")
            n = 7 - ((seg[0] >> 1) & 7)
            out += seg[1:1 + n]
            if seg[0] & 0x01:
                return out
            toggle ^= 0x10


def show(sdo, index, sub, name=""):
    try:
        v = sdo.read(index, sub)
        ints = []
        if len(v) in (1, 2, 4):
            u = int.from_bytes(v, "little")
            sgn = int.from_bytes(v, "little", signed=True)
            ints = ["%d" % u] + (["(signed %d)" % sgn] if sgn != u else []) + ["0x%X" % u]
        text = v.decode("latin-1") if len(v) > 4 and all(32 <= b < 127 for b in v.rstrip(b"\0")) else ""
        print("%04X:%-3d %-28s %-12s %s %s" % (index, sub, name, v.hex(" "), " ".join(ints), repr(text) if text else ""))
    except socket.timeout:
        print("%04X:%-3d %-28s no reply" % (index, sub, name))
    except RuntimeError as e:
        print("%04X:%-3d %-28s %s" % (index, sub, name, e))


DISCOVER = [
    (0x1000, 0, "device type"), (0x1001, 0, "error register"), (0x1008, 0, "device name"),
    (0x1009, 0, "hardware version"), (0x100A, 0, "software version"), (0x1017, 0, "heartbeat time"),
    (0x1018, 1, "vendor id"), (0x1018, 2, "product code"), (0x1018, 3, "revision"),
    (0x603F, 0, "error code"), (0x6040, 0, "controlword"), (0x6041, 0, "statusword"),
    (0x6042, 0, "vl target velocity"), (0x6043, 0, "vl velocity demand"), (0x6044, 0, "vl velocity actual"),
    (0x6046, 1, "vl min amount"), (0x6046, 2, "vl max amount"), (0x6048, 1, "vl accel delta"),
    (0x6048, 2, "vl accel time"), (0x6049, 1, "vl decel delta"), (0x6049, 2, "vl decel time"),
    (0x6060, 0, "modes of operation"), (0x6061, 0, "modes display"), (0x6502, 0, "supported modes"),
    (0x6075, 0, "motor rated current"), (0x6076, 0, "motor rated torque"), (0x6077, 0, "torque actual"),
    (0x6078, 0, "current actual"), (0x6079, 0, "DC link voltage"),
]
for n in range(4):
    DISCOVER += [(0x1400 + n, 1, "RPDO%d COB-ID" % (n + 1)), (0x1400 + n, 2, "RPDO%d type" % (n + 1)),
                 (0x1600 + n, 0, "RPDO%d mapped count" % (n + 1))]
    DISCOVER += [(0x1600 + n, s, "RPDO%d map %d" % (n + 1, s)) for s in range(1, 5)]
    DISCOVER += [(0x1800 + n, 1, "TPDO%d COB-ID" % (n + 1)), (0x1800 + n, 2, "TPDO%d type" % (n + 1)),
                 (0x1800 + n, 5, "TPDO%d event timer" % (n + 1)), (0x1A00 + n, 0, "TPDO%d mapped count" % (n + 1))]
    DISCOVER += [(0x1A00 + n, s, "TPDO%d map %d" % (n + 1, s)) for s in range(1, 5)]
# Bonfiglioli actual-value parameters, guessed as objects 0x2000 + parameter number
for p, name in ((210, "P210 stator frequency"), (211, "P211 rms current"), (212, "P212 output voltage"),
                (213, "P213 active power"), (222, "P222 DC link voltage"), (224, "P224 torque"),
                (240, "P240 actual speed"), (241, "P241 actual frequency"), (259, "P259 current error"),
                (412, "P412 local/remote"), (385, "P385 CAN baud rate"), (387, "P387 node id")):
    DISCOVER.append((0x2000 + p, 0, name))

if __name__ == "__main__":
    sdo = Sdo()
    if sys.argv[1:] == ["--discover"]:
        for index, sub, name in DISCOVER:
            show(sdo, index, sub, name)
    else:
        for a in sys.argv[1:]:
            i, _, s = a.partition(":")
            show(sdo, int(i, 0), int(s or "0", 0))
