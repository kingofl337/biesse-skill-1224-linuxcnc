#!/usr/bin/env python3
# Biesse Skill 1224 - pneumatic valves on the SMC EX260 interface (CANopen node 11, Biesse AL4 A21).
#
# Drives the drill block (BH10 boring unit 1): its up/down pair and the ten vertical drill valves.
#   O.334 = output 31 SB1Y22 drill block DOWN, O.335 = output 32 SB1Y21 drill block UP
#   (double-solenoid valve: it holds its position when both coils are off).
#   valves.drill-head-select TRUE  -> DOWN coil on, UP coil off
#   valves.drill-head-select FALSE -> UP coil on,   DOWN coil off
#   valves.enable FALSE (machine off) -> both coils off (the block stays where it is).
#   valves.drill-number 1-10 (motion.analog-out-00, set by M6 for tools T21-T30) -> that drill's
#   "lower vertical spindle" valve O.324-O.333 (outputs 21-30, SB1Y31-SB1Y40) is on while the drill
#   head is selected; 0 = no drill.
#   valves.drill-mask (motion.analog-out-01, M68 E1 Q<mask>) = extra drills lowered with it while the head is
#   selected: bit 0 = drill 1 ... bit 9 = drill 10 (e.g. Q192 = drills 7 and 8). M6 and M11 clear it.
# Manual mode (the DRILL BANK page, set by the screen with hal.set_p): valves.manual TRUE uses
#   valves.manual-block-down and valves.manual-mask (bit 0 = drill 1) instead of the G-code pins, also with
#   the machine off; it is dropped while a G-code program runs (valves.program-idle FALSE). In manual the
#   drills and the block are independent: a drill can be lowered with the block up.
# Interlock: the drill block is not lowered while the router spindle runs (valves.spindle-on).
# Safety: at start the SMC unit's heartbeat watchdog is set (LinuxCNC heartbeat node 1, from
# biesse_vfd.py, 500 ms); on loss of the heartbeat the unit switches every output off (its error
# mode 0x6206 = 0xFF, error value 0x6207 = 0, read 2026-12-22).
# Writes only objects 0x6200 sub 3/4 (outputs 17-32; 17-20 are kept off) and 0x1016:1.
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
DOWN, UP = 0x40, 0x80             # 0x6200:4 bits for outputs 31 and 32 (as bits 14/15 of the word below)


def drill_bits(n):
    # outputs 17-32 as one 16-bit word (0x6200:3 low byte, 0x6200:4 high byte); drill n = output 20 + n
    return 1 << (n + 3) if 1 <= n <= 10 else 0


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
    h.newpin("drill-number", hal.HAL_FLOAT, hal.HAL_IN)      # 1-10 = drill to lower with the block
    h.newpin("drill-mask", hal.HAL_FLOAT, hal.HAL_IN)        # extra drills, bit 0 = drill 1
    h.newpin("manual", hal.HAL_BIT, hal.HAL_IN)              # DRILL BANK page in control
    h.newpin("manual-block-down", hal.HAL_BIT, hal.HAL_IN)
    h.newpin("manual-mask", hal.HAL_S32, hal.HAL_IN)         # drills to lower, bit 0 = drill 1
    h.newpin("program-idle", hal.HAL_BIT, hal.HAL_IN)        # no G-code running (manual allowed)
    h.newpin("manual-active", hal.HAL_BIT, hal.HAL_OUT)
    h.newpin("drill-active", hal.HAL_S32, hal.HAL_OUT)       # drill valve on now (0 = none)
    h.newpin("drills-down", hal.HAL_U32, hal.HAL_OUT)        # all drill valves on now, bit 0 = drill 1
    h.newpin("drill-head-down-cmd", hal.HAL_BIT, hal.HAL_OUT)
    h.newpin("drill-head-up-cmd", hal.HAL_BIT, hal.HAL_OUT)
    h.newpin("blocked", hal.HAL_BIT, hal.HAL_OUT)            # select refused by the spindle interlock
    h.newpin("online", hal.HAL_BIT, hal.HAL_OUT)
    h.newpin("error-count", hal.HAL_U32, hal.HAL_OUT)
    h.ready()
    print("valves: drill block on SMC node %d (up/down outputs 31/32, drills 1-10 outputs 21-30)" % NODE, flush=True)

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
                manual = h["manual"] and h["program-idle"]
                h["manual-active"] = manual
                if manual:
                    select = h["manual-block-down"]
                    drill, extra = 0, h["manual-mask"] & 0x3FF
                else:
                    select = h["drill-head-select"]
                    drill = int(round(h["drill-number"]))
                    drill = drill if 1 <= drill <= 10 else 0
                    extra = int(round(h["drill-mask"])) & 0x3FF
                blocked = (select or (manual and extra)) and h["spindle-on"]
                if not (h["enable"] or manual):
                    out, drill = 0, 0
                elif manual:
                    # manual: drills and block independently (a drill can go down with the block up)
                    out = 0 if blocked else (extra << 4)
                    out |= (DOWN << 8) if select and not blocked else (UP << 8)
                elif select and not blocked:
                    out = (DOWN << 8) | drill_bits(drill) | (extra << 4)
                else:
                    out, drill = UP << 8, 0
                h["blocked"] = blocked
                h["drill-active"] = drill
                h["drills-down"] = (out >> 4) & 0x3FF
                h["drill-head-down-cmd"] = bool(out & (DOWN << 8))
                h["drill-head-up-cmd"] = bool(out & (UP << 8))
                if out != last or t0 - last_write > REFRESH:
                    if last is None or (out ^ last) & 0xFF or t0 - last_write > REFRESH:
                        sdo.write(0x6200, 3, out & 0xFF, 1)
                    sdo.write(0x6200, 4, out >> 8, 1)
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
