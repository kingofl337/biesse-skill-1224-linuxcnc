#!/usr/bin/env python3
# Biesse Skill 1224 - pneumatic valves on the SMC EX260 interface (CANopen node 11, Biesse AL4 A21).
#
# For now only the drill block (BH10 boring unit 1) up/down pair is driven:
#   O.334 = output 31 SB1Y22 drill block DOWN, O.335 = output 32 SB1Y21 drill block UP
#   (double-solenoid valve: it holds its position when both coils are off).
#   valves.drill-head-select TRUE  -> DOWN coil on, UP coil off
#   valves.drill-head-select FALSE -> UP coil on,   DOWN coil off
#   valves.enable FALSE (machine off) -> both coils off (the block stays where it is).
# Interlock: the drill block is not lowered while the router spindle runs (valves.spindle-on).
# Safety: at start the SMC unit's heartbeat watchdog is set (LinuxCNC heartbeat node 1, from
# biesse_vfd.py, 500 ms); on loss of the heartbeat the unit switches every output off (its error
# mode 0x6206 = 0xFF, error value 0x6207 = 0, read 2026-12-22).
# Writes only object 0x6200 sub 4 (outputs 25-32) and 0x1016:1. Drills 1-10 (outputs 21-30) stay off.
#
#   HAL: loadusr -Wn valves python3 biesse_valves.py
import socket
import struct
import sys
import time

IFACE = "can0"
NODE = 11
PERIOD = 0.05
REFRESH = 1.0                      # s, rewrite the outputs even if unchanged
TIMEOUT = 0.1
HEARTBEAT = (1 << 16) | 500       # node 1, 500 ms
DOWN, UP = 0x40, 0x80             # 0x6200:4 bits for outputs 31 and 32


class Sdo:
    def __init__(self):
        self.s = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        self.s.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_FILTER, struct.pack("=II", 0x580 + NODE, 0x7FF))
        self.s.bind((IFACE,))
        self.s.settimeout(TIMEOUT)

    def _reply(self, index, sub):
        while True:
            can_id, dlc, d = struct.unpack("=IB3x8s", self.s.recv(16))
            if d[1] | (d[2] << 8) == index and d[3] == sub:
                return d

    def _send(self, data):
        self.s.send(struct.pack("=IB3x8s", 0x600 + NODE, 8, bytes(data).ljust(8, b"\0")))

    def read(self, index, sub):
        self._send([0x40, index & 0xFF, index >> 8, sub])
        d = self._reply(index, sub)
        if d[0] == 0x80 or d[0] & 0xE2 != 0x42:
            raise ValueError("read 0x%04X:%d: %s" % (index, sub, d.hex()))
        n = 4 - ((d[0] >> 2) & 3) if d[0] & 1 else 4
        return int.from_bytes(d[4:4 + n], "little")

    def write(self, index, sub, value, size):
        self._send([{1: 0x2F, 2: 0x2B, 4: 0x23}[size], index & 0xFF, index >> 8, sub] +
                   list(value.to_bytes(4, "little")))
        d = self._reply(index, sub)
        if d[0] != 0x60:
            raise ValueError("write 0x%04X:%d aborted: %s" % (index, sub, d.hex()))


def main():
    import hal
    h = hal.component("valves")
    h.newpin("enable", hal.HAL_BIT, hal.HAL_IN)              # machine on
    h.newpin("spindle-on", hal.HAL_BIT, hal.HAL_IN)          # router spindle running: no drill block down
    h.newpin("drill-head-select", hal.HAL_BIT, hal.HAL_IN)   # TRUE = drill block down
    h.newpin("drill-head-down-cmd", hal.HAL_BIT, hal.HAL_OUT)
    h.newpin("drill-head-up-cmd", hal.HAL_BIT, hal.HAL_OUT)
    h.newpin("blocked", hal.HAL_BIT, hal.HAL_OUT)            # select refused by the spindle interlock
    h.newpin("online", hal.HAL_BIT, hal.HAL_OUT)
    h.newpin("error-count", hal.HAL_U32, hal.HAL_OUT)
    h.ready()
    print("valves: drill block up/down on SMC node %d (outputs 31/32)" % NODE, flush=True)

    sdo = None
    last, last_write, errors, configured = None, 0.0, 0, False
    try:
        while True:
            t0 = time.monotonic()
            try:
                if sdo is None:
                    sdo = Sdo()
                if not configured:
                    if sdo.read(0x1016, 1) != HEARTBEAT:
                        sdo.write(0x1016, 1, HEARTBEAT, 4)
                        print("valves: SMC heartbeat watchdog set (node 1, 500 ms)", flush=True)
                    configured = True
                select = h["drill-head-select"]
                blocked = select and h["spindle-on"]
                if not h["enable"]:
                    out = 0
                elif select and not blocked:
                    out = DOWN
                else:
                    out = UP
                h["blocked"] = blocked
                h["drill-head-down-cmd"] = bool(out & DOWN)
                h["drill-head-up-cmd"] = bool(out & UP)
                if out != last or t0 - last_write > REFRESH:
                    sdo.write(0x6200, 4, out, 1)
                    last, last_write = out, t0
                h["online"] = True
            except (socket.timeout, OSError, ValueError) as e:
                errors += 1
                h["error-count"] = errors
                h["online"] = False
                if errors % 50 == 1:
                    print("valves: communication error: %s" % e, flush=True)
                if sdo is not None:
                    sdo.s.close()
                sdo, last, configured = None, None, False
                time.sleep(0.5)
            time.sleep(max(0.0, PERIOD - (time.monotonic() - t0)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
