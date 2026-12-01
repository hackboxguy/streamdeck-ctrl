#!/bin/bash
# Toggle local dimming on the display FPGA, keeping the choice where every app
# with LD/PC buttons keeps it (fpga-ldpc-lib.sh: the file, the protocol rule).
# $1 = requested state ("on" or "off")

set -u
cd "$(dirname "$0")" || exit 1
. ./fpga-ldpc-lib.sh

case "${1:-}" in
    on|off) STATE="$1" ;;
    *)
        echo "local-dimming: expected requested state 'on' or 'off'" >&2
        exit 2
        ;;
esac
PREVIOUS_STATE=$([ "$STATE" = on ] && echo off || echo on)

# Through display-hub's LD record first (no lock held: the hub takes it around its writes).
HUB_OUT=$(hub_ldpc_set ld "$STATE")
case $? in
    0)
        # shellcheck disable=SC2086 # "<fpga> <ld> <pc>"
        set -- $HUB_OUT
        DEVICE=$([ "$1" = spartan7 ] && echo fpganew || echo fpga)
        if ! save_both "$2" "$3" "$DEVICE"; then
            echo "local-dimming: written through display-hub but failed to update $STATE_FILE" >&2
        fi
        if [ "ld" = ld ]; then
            notify_key display.pixel_compensation "$3"   # LD off takes PC off
        fi
        notify_key display.local_dimming "$STATE"
        echo "local-dimming: $STATE (display-hub, $1)"
        exit 0
        ;;
    1)
        echo "local-dimming: display-hub refused; restoring Stream Deck icon" >&2
        notify_key display.local_dimming "$PREVIOUS_STATE"
        exit 1
        ;;
esac

# No hub path: the FPGA directly, as before. Action scripts run asynchronously; the shared lock
# keeps rapid presses across both keys ordered at the FPGA. flock is on the Pi target; continue
# safely if a minimal image does not provide it.
if command -v flock >/dev/null 2>&1; then
    exec 9>"$LOCK_FILE"
    flock -x 9
fi

DEVICE=$(fpga_device)
if ! set_fpga localdim "$STATE" "$DEVICE"; then
    echo "local-dimming: FPGA write failed ($DEVICE); restoring Stream Deck icon" >&2
    notify_key display.local_dimming "$PREVIOUS_STATE"
    exit 1
fi

if ! save_choice local_dimming "$STATE" "$DEVICE"; then
    # The FPGA write succeeded, so keep the icon even if the shared record
    # could not be updated.
    echo "local-dimming: wrote FPGA but failed to update $STATE_FILE" >&2
fi

notify_key display.local_dimming "$STATE"
echo "local-dimming: $STATE ($DEVICE, $STATE_FILE)"
