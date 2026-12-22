# Spindle control over CANopen – plan

Bonfiglioli ACT 401 (CM-CAN, node 91, 500 kbit/s, DS402 velocity mode), spindle only.
Status 2026-12-22: read-only monitor running (`biesse_vfd.py`, RUN page SPINDLE row). Nothing writes to
the drive yet.

## How Biesse wired it (schematic sheets 250–251)

| Signal | Wiring | Drive side |
|---|---|---|
| Run enable / start clockwise | old I/O output **O.17** (+A-AL4 A3) switches 24 V (AS14) → AS16 | **X210A.4 = S2IND** (P68 start clockwise = S2IND) |
| Controller release | jumper X210A.1–X210A.3 | **S1IND** always on |
| Drive fault | drive relay **X10** in the safety chain AP190/AP191 | fault opens the safety circuit |
| Spindle stopped | drive output X210B.3 → relay **AS1K2 "inverter idle"** → old input I.33 | |
| Mains | contactor **AS1K1** (coil AG144/AG10, machine power) | L1–L3 |
| Stopped-spindle relay | old output O.0 (+A-AL4 A2) → AS110 → sheet 1110 | not the drive |

The drive only runs when S1IND AND (S2IND OR S3IND) are on (manual 9.2), and then follows the CANopen
controlword because P412 = 1.

## Drive settings found (read-only)

- P412 = 1 (control via state machine) in all data sets; P68 start CW = S2IND, P69 start CCW = off.
- P70/P71 data-set inputs off, P414 = 0 → the drive always powers up in **data set 1** (factory 4-pole
  50 Hz motor). Biesse's controller most likely selected the spindle data set over CAN (P414) at start-up.
  Data set 3 (10 kW, 400 Hz, 2 pole pairs, max 800 Hz) looks like the electrospindle → **confirm from the
  spindle nameplate**.
- **P388 CAN error behaviour = 0 (no reaction)**: on bus loss the spindle keeps running.
- P392 = 2: stop by ramp. Heartbeat/guarding all 0.

## Settings written to the drive (2026-12-22, with the user's OK)

| Parameter | Was | Now | Why |
|---|---|---|---|
| P388 CAN error behaviour | 0 (no reaction) | **3** (quick stop) | stop the spindle if LinuxCNC/CAN dies |
| 0x1016:1 heartbeat consumer | 0 | **node 1, 500 ms** | LinuxCNC must send heartbeat 0x701 every ~100 ms (tested: drive faults 0x2301 when it stops, with P388 = 1) |
| P613 current limit, data sets 1–4 | 58.0 / 20.0 / 50.0 / 50.0 A | **16.0 A** (6 A stalled the spindle: it needs ~14 A magnetizing, mostly reactive) | machine runs on a 20 A / 208 V breaker stepped up to ~408 V (~7.2 kVA); the drive lowers its frequency to hold the limit instead of tripping the breaker. 16 A caps roughly 4 kW real power at full voltage; watch the kW readout, not the amps. |

Wiring: user jumpered AS14 → AS16 across old output O.17, so S2IND is on whenever the safety relay AP1K1 is
(E-stop drops it and the drive mains contactor AS1K1).
| P434 ramp set-point, data set 3 | 1 (internal reference: fixed frequency = 0 Hz) | **2** (reference line value = CANopen 0x6042) | so the drive follows LinuxCNC's speed; biesse_vfd.py checks it at start-up |
| P414 data set, P420/P421 ds3 | 0 → ds1; 5.00 Hz/s | **3**; **40.00 Hz/s** | written by biesse_vfd.py at start-up from [SPINDLE_VFD] |

Second jumper: user jumpered AG144 → SA13 across old output O.13 ("enable slot 1"), which energizes the spindle
output contactor SA1K1 (sheet 1110) whenever the safety relay is on; E-stop drops it.

**First spins 2026-12-22:** M3 S1000 and S3000 work. At 3000 rpm: 100 Hz, ~101 V, ~8 A, 0.1–0.3 kW unloaded,
0 → 3000 rpm in ~3 s, at-speed reported.

## Steps

### 1. Prerequisites (no spindle motion)

1. **S2IND from LinuxCNC (wiring, user):** a 24 V relay driven by a LinuxCNC output, its contact from
   AS14 (24 V) to AS16 (X210A.4) in place of old output O.17. HAL drives it only while the machine is
   on and out of E-stop, so E-stop removes the hardware enable independent of CAN.
   *Need: which LinuxCNC output is free (YMTL2P CN3 `nyx.0.out-NN`, or the I/O rack once working).*
2. **Spindle nameplate** → which data set (and max rpm for `[SPINDLE_0]`).
3. **can0 at boot** (user, sudo): e.g. `/etc/network/interfaces.d/can0` or a systemd-networkd unit,
   500 kbit/s.
4. **Bus-loss protection (first writes to the drive, with the user's OK):**
   - P388 = 3 (quick stop on bus loss, using the braking resistor) – or 1 (error/coast) if preferred;
   - heartbeat consumer 0x1016:1 = LinuxCNC's node and ~500 ms, with LinuxCNC producing a heartbeat every
     100 ms, so the drive stops if LinuxCNC or the cable dies. Write these at every start-up.
   - Verify by reading back; test with mains off (fault F2021–F2023 / Fnn on the keypad).

### 2. Control component (extend biesse_vfd.py)

- Start-up: select data set (P414), heartbeat config, NMT start node 91, fault reset if needed.
- Commands via Biesse's RPDO2 0x35B (controlword + target rpm) at ~20 Hz; feedback from TPDO2 0x2DB
  (status, rpm, torque, current) with the event timer shortened, plus the SDO-read extras already there.
- HAL: `vfd.speed-cmd` ← `spindle.0.speed-out` (rpm), `vfd.run` ← `spindle.0.on`,
  `vfd.enable` ← machine on; `spindle.0.at-speed` ← statusword bit 10; `spindle.0.speed-in` ← actual rpm;
  fault → ALARMS and machine stop. M3 = 0x06 → 0x07 → 0x0F + speed; M5 = 0x07 (ramp stop, P392 = 2).
  No M4 (P69 off; spindle has no reverse).
- LinuxCNC waits for at-speed before cutting (`spindle.0.at-speed`).

### 3. Tests (mains on only when asked)

1. Mains off: enable chain (S2IND input bit in P250 follows the relay), heartbeat loss → drive fault.
2. Mains on, `M3 S3000`: rpm/current/voltage readouts vs keypad (confirm scales), at-speed.
3. Speed steps up to the working range; `M5` ramp-down time.
4. E-stop while spinning → S2IND drops, spindle stops; safety chain behaviour.
5. Unplug CAN / kill LinuxCNC while spinning → quick stop via heartbeat.
6. Fault and fault reset (15 s lockout after a fault).
