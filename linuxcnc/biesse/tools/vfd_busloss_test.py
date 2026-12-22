#!/usr/bin/env python3
# One-off: configure and test the spindle VFD's CAN bus-loss protection (Bonfiglioli ACT401, node 91).
#  1. writes P388 CAN error behaviour = 3 (quick stop) and heartbeat consumer 0x1016:1 = node 1 / 500 ms,
#     reading each back;
#  2. sends a heartbeat (COB 0x701) every 100 ms for 3 s, then stops;
#  3. after 2 s of silence reads the statusword and P260 current error (expect a CAN fault);
#  4. after the 15 s fault lockout, resets the fault (controlword 0x80 edge) and re-reads.
# The motor is never commanded to run: no enable / switch-on controlword is sent.
import socket
import struct
import time

NODE = 91
HB_NODE = 1
HB_MS = 500


class Sdo:
    def __init__(self, iface="can0"):
        self.s = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        self.s.bind((iface,))
        self.s.settimeout(0.3)

    def raw(self, cob, data):
        self.s.send(struct.pack("=IB3x8s", cob, len(data), bytes(data).ljust(8, b"\0")))

    def _reply(self, index, sub):
        while True:
            can_id, dlc, d = struct.unpack("=IB3x8s", self.s.recv(16))
            if can_id & 0x7FF == 0x580 + NODE and d[1] | (d[2] << 8) == index and d[3] == sub:
                return d

    def read(self, index, sub=0):
        self.raw(0x600 + NODE, [0x40, index & 0xFF, index >> 8, sub])
        d = self._reply(index, sub)
        if d[0] == 0x80:
            raise RuntimeError("read abort 0x%08X" % struct.unpack("<I", d[4:8]))
        n = 4 - ((d[0] >> 2) & 3) if d[0] & 1 else 4
        return int.from_bytes(d[4:4 + n], "little")

    def write(self, index, sub, value, size):
        cmd = {1: 0x2F, 2: 0x2B, 4: 0x23}[size]
        self.raw(0x600 + NODE, [cmd, index & 0xFF, index >> 8, sub] + list(value.to_bytes(4, "little")))
        d = self._reply(index, sub)
        if d[0] != 0x60:
            raise RuntimeError("write abort 0x%08X" % struct.unpack("<I", d[4:8]))


def status(sdo, label):
    sw = sdo.read(0x6041)
    err = sdo.read(0x2000 + 260)
    print("%-28s statusword 0x%04X  fault bit %d  P260 current error %d" % (label, sw, (sw >> 3) & 1, err))
    return sw, err


sdo = Sdo()
print("before:  P388 = %d   0x1016:1 = 0x%08X" % (sdo.read(0x2000 + 388), sdo.read(0x1016, 1)))
import sys
ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
MODE = int(ARGS[0]) if ARGS else 3      # P388 for the test: 1 = error (shows a fault)
FINAL = int(ARGS[1]) if len(ARGS) > 1 else MODE   # P388 to leave set afterwards
sdo.write(0x2000 + 388, 0, MODE, 2)
sdo.write(0x1016, 1, (HB_NODE << 16) | HB_MS, 4)
print("after:   P388 = %d   0x1016:1 = 0x%08X" % (sdo.read(0x2000 + 388), sdo.read(0x1016, 1)))
status(sdo, "start")
OPERATIONAL = "--operational" in sys.argv
if OPERATIONAL:
    sdo.raw(0x000, [0x01, NODE])          # NMT start remote node (communication state only)
    time.sleep(0.3)
    print("NMT: node %d set operational" % NODE)

print("sending heartbeat 0x%03X every 100 ms for 3 s ..." % (0x700 + HB_NODE))
t_end = time.time() + 3
while time.time() < t_end:
    sdo.raw(0x700 + HB_NODE, [0x05])
    time.sleep(0.1)
status(sdo, "while heartbeat was running")
print("heartbeat stopped; waiting 2 s ...")
time.sleep(2)
sw, err = status(sdo, "2 s after heartbeat stopped")
print("RESULT:", "bus-loss protection TRIPPED (fault)" if sw & 0x08 else "no fault - protection did NOT trip")

if sw & 0x08:
    print("waiting 16 s for the fault lockout, then resetting the fault ...")
    time.sleep(16)
    sdo.write(0x6040, 0, 0x00, 2)
    sdo.write(0x6040, 0, 0x80, 2)
    time.sleep(0.2)
    sdo.write(0x6040, 0, 0x00, 2)
    time.sleep(0.5)
    status(sdo, "after fault reset")
if OPERATIONAL:
    sdo.raw(0x000, [0x80, NODE])          # NMT enter pre-operational
    time.sleep(0.3)
    print("NMT: node %d back to pre-operational" % NODE)
if FINAL != MODE:
    sdo.write(0x2000 + 388, 0, FINAL, 2)
print("final:   P388 = %d   0x1016:1 = 0x%08X" % (sdo.read(0x2000 + 388), sdo.read(0x1016, 1)))
