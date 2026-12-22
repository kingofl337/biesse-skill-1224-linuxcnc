#!/bin/sh
# Find the CAN bit rate of the spindle VFD (Bonfiglioli ACT401 + CM-CAN) by LISTENING only.
# can0 is brought up in listen-only mode for each rate: nothing is ever transmitted.
# Run as root:  sudo sh can-scan.sh [seconds-per-rate]   (log: /tmp/can-scan.log)
# Tip: power-cycling the VFD during a rate's window makes a CANopen node send its boot-up message.

SECS=${1:-10}
LOG=/tmp/can-scan.log
RATES="125000 250000 500000 1000000 50000 20000 10000 800000"

echo "CAN listen-only scan, $SECS s per rate, $(date)" | tee $LOG
for R in $RATES; do
    ip link set can0 down 2>/dev/null
    if ! ERR=$(ip link set can0 up type can bitrate $R listen-only on 2>&1); then
        echo "$R: could not bring can0 up: $ERR" | tee -a $LOG
        continue
    fi
    # frames plus error frames (-e), with absolute timestamps
    timeout $SECS candump -t a -e can0,0:0,#FFFFFFFF > /tmp/can-scan-$R.txt 2>&1
    FRAMES=$(grep -vc "ERRORFRAME" /tmp/can-scan-$R.txt)
    ERRS=$(grep -c "ERRORFRAME" /tmp/can-scan-$R.txt)
    STATE=$(ip -details link show can0 | grep -o "can state [A-Z-]*")
    echo "$R bit/s: $FRAMES frames, $ERRS error frames, $STATE" | tee -a $LOG
    grep -v "ERRORFRAME" /tmp/can-scan-$R.txt | head -8 | sed 's/^/    /' | tee -a $LOG
done
ip link set can0 down
echo "done - can0 left down. Full dumps: /tmp/can-scan-<rate>.txt" | tee -a $LOG
