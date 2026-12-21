#!/bin/bash

# Health monitor for the IceCube station.
#
# The IceCube station is separate from the 6 ARISE stations (its own TAXI DAQ
# and ARISE CHK box, its own data folder at a lower rate). This script runs a
# reduced set of the ARISE checks and keeps its alert state fully separate from
# ARISE, so nothing collides and nothing leaks into the ARISE web dashboard.
# It reuses the shared alert plumbing in alert_lib.sh.

# Load Central Config
source "$(dirname "$0")/../config/common.env"

# Separate state directory and history CSV (isolated from ARISE)
ALERT_STATE_DIR="$LOG_DIR/icecube_alert_state"
mkdir -p "$ALERT_STATE_DIR"
ALERT_HISTORY="$LOG_DIR/icecube_alert_history.csv"

# Shared alert plumbing: log_alert, fire_sentinel, clear_sentinel,
# send_slack, send_notification
source "$(dirname "$0")/alert_lib.sh"

# Check that email recipients are configured before doing anything else
if [ -z "$EMAIL_RECIPIENTS" ]; then
    echo "ERROR: EMAIL_RECIPIENTS is not set in config. Cannot send alerts. Exiting."
    exit 1
fi

# Flags
ERROR_FOUND=0
ERROR_MSG="WARNING: Issues detected on IceCube DAQ ($(hostname)):
Timestamp: $(date)"
RESOLVED_FOUND=0
RESOLVED_MSG="Issues resolved on IceCube DAQ ($(hostname)):
Timestamp: $(date)"
FOLLOWUP_FOUND=0
FOLLOWUP_MSG="Issues still ongoing after 24h on IceCube DAQ ($(hostname)):
Timestamp: $(date)"

# ================= 1. NETWORK + DATA CHECKS (layered) =================
WRLEN_SENTINEL="$ALERT_STATE_DIR/alert_icecube_wrlen"
TAXI_SENTINEL="$ALERT_STATE_DIR/alert_icecube_taxi"
LIVE_SENTINEL="$ALERT_STATE_DIR/alert_icecube_live"
WRTS_SENTINEL="$ALERT_STATE_DIR/alert_icecube_wrts"
WRTS_LAST="$ALERT_STATE_DIR/wrts_last_icecube"

# --- Layer 1: WR-LEN switch ---
if [ -z "$ICECUBE_WRLEN_IP" ]; then
    WRLEN_OK=1
elif ping -c 1 -W 5 "$ICECUBE_WRLEN_IP" &> /dev/null; then
    clear_sentinel "$WRLEN_SENTINEL" wrlen icecube \
        "IceCube: WR-LEN switch ($ICECUBE_WRLEN_IP) is reachable again."
    WRLEN_OK=1
else
    fire_sentinel "$WRLEN_SENTINEL" wrlen icecube \
        "[FAIL] IceCube: WR-LEN switch ($ICECUBE_WRLEN_IP) is unreachable."
    WRLEN_OK=0
fi

# --- Layer 2: TAXI DAQ (only if WR-LEN is OK) ---
if [ $WRLEN_OK -eq 1 ]; then
    if [ -z "$ICECUBE_TAXI_IP" ]; then
        TAXI_OK=1
    elif ping -c 1 -W 5 "$ICECUBE_TAXI_IP" &> /dev/null; then
        clear_sentinel "$TAXI_SENTINEL" taxi icecube \
            "IceCube: TAXI DAQ ($ICECUBE_TAXI_IP) is reachable again."
        TAXI_OK=1
    else
        fire_sentinel "$TAXI_SENTINEL" taxi icecube \
            "[FAIL] IceCube: TAXI DAQ ($ICECUBE_TAXI_IP) is unreachable (WR-LEN OK)."
        TAXI_OK=0
    fi
else
    TAXI_OK=0
fi

# --- Layer 3: Data freshness (only if both network layers are OK) ---
# Lower data rate than ARISE, so the staleness threshold is configurable and
# the ARISE 15GB size check is intentionally omitted.
if [ $WRLEN_OK -eq 1 ] && [ $TAXI_OK -eq 1 ] && [ -n "$ICECUBE_DATA_DIR" ]; then
    LIVE_CHECK=$(timeout 30 find "$ICECUBE_DATA_DIR" -name "$ICECUBE_DATA_PATTERN" \
        -mmin -"$ICECUBE_DATA_MAX_AGE_MIN" -size +0c -print -quit 2>/dev/null)

    if [ -z "$LIVE_CHECK" ]; then
        fire_sentinel "$LIVE_SENTINEL" live icecube \
            "[FAIL] IceCube: No data written in last $ICECUBE_DATA_MAX_AGE_MIN mins (network OK)."
    else
        clear_sentinel "$LIVE_SENTINEL" live icecube \
            "IceCube: Data is being written again."

        # --- WR timestamps (only once data is known to be flowing) ---
        # Same check as the ARISE stations: the WR (0x8000) timestamps in the
        # last COMPLETED file (2nd-newest by mtime; the newest is still open)
        # must match the day/time in its filename. The candidate must be at
        # least ICECUBE_MIN_FILE_SIZE so a truncated stub is never judged.
        WRTS_FILE=$(timeout 30 find "$ICECUBE_DATA_DIR" -name "$ICECUBE_DATA_PATTERN" \
            -mmin -$(( ${ICECUBE_DATA_MAX_AGE_MIN:-180} * 2 )) \
            -size +"${ICECUBE_MIN_FILE_SIZE:-1M}" -printf '%T@ %p\n' 2>/dev/null \
            | sort -nr | sed -n '2p' | cut -d' ' -f2-)
        # This runs at :25 and :55 against hourly files, so the same completed
        # file is the candidate twice; a closed file cannot change, so the
        # second look is skipped (an inconclusive result is retried).
        if [ -n "$WRTS_FILE" ] && [ "$WRTS_FILE" != "$(cat "$WRTS_LAST" 2>/dev/null)" ]; then
            WRTS_CHECKER="$(dirname "$0")/check_wr_timestamps.py"
            # python3 exits 2 when it cannot open the script -- the same code
            # we treat as "cannot evaluate this file". Without this guard a
            # missing checker disables the WR check silently and forever.
            WRTS_OUT=""
            if [ ! -f "$WRTS_CHECKER" ]; then
                fire_sentinel "$WRTS_SENTINEL" wrts icecube \
                    "[FAIL] IceCube: WR timestamp checker missing at $WRTS_CHECKER"
                WRTS_RC=127
            else
                WRTS_OUT=$(timeout 60 python3 "$WRTS_CHECKER" "$WRTS_FILE" 2>&1)
                WRTS_RC=$?
            fi
            # full checker output to the log; the alert text below stays one plain sentence
            if [ $WRTS_RC -ne 0 ] && [ $WRTS_RC -ne 2 ] && [ $WRTS_RC -ne 4 ] && [ $WRTS_RC -ne 124 ] && [ -n "$WRTS_OUT" ]; then
                echo "IceCube: WR checker output for $(basename "$WRTS_FILE") (rc=$WRTS_RC): $WRTS_OUT"
            fi
            case $WRTS_RC in
                0)
                    clear_sentinel "$WRTS_SENTINEL" wrts icecube \
                        "IceCube: WR timestamps OK again."
                    ;;
                1)
                    # The checker prints one "Reason: ..." sentence for a mismatch.
                    WRTS_WHY=$(printf '%s\n' "$WRTS_OUT" | sed -n 's/^Reason: //p' | head -n 1)
                    [ -n "$WRTS_WHY" ] || WRTS_WHY="the checker gave no reason (output in the health log)"
                    fire_sentinel "$WRTS_SENTINEL" wrts icecube \
                        "[FAIL] IceCube: WR timestamps wrong: $WRTS_WHY."
                    ;;
                2|4|124)
                    # Cannot evaluate this file (unparseable/unreadable), the checker crashed, or the
                    # check timed out. Neutral for alerting, but say so: silence
                    # here is indistinguishable from the check never running.
                    case $WRTS_RC in
                        124) WRTS_WHY="timed out after 60 s" ;;
                        4)   WRTS_WHY="the checker crashed (${WRTS_OUT#WR check crashed: })" ;;
                        *)   WRTS_WHY="${WRTS_OUT##*: }" ;;
                    esac
                    echo "IceCube: WR check inconclusive on $(basename "$WRTS_FILE"): $WRTS_WHY"
                    ;;
                126|127)
                    # The checker itself could not be run -- missing python3,
                    # not executable, wrong path. That is a deployment fault
                    # that would otherwise disable this check forever, unseen.
                    fire_sentinel "$WRTS_SENTINEL" wrts icecube \
                        fire_sentinel "$WRTS_SENTINEL" wrts icecube \
                            "[FAIL] IceCube: WR timestamp check could not run (python3 or timeout missing or not executable, rc=$WRTS_RC)."
                    ;;
                *)
                    echo "IceCube: WR check returned unexpected rc=$WRTS_RC on $(basename "$WRTS_FILE")"
                    ;;
            esac
            if [ $WRTS_RC -eq 0 ] || [ $WRTS_RC -eq 1 ] || [ $WRTS_RC -eq 3 ]; then
                echo "$WRTS_FILE" > "$WRTS_LAST"
            fi
        fi
    fi
fi

# ================= 2. CHK BOX CHECK (silent, escalates at 12h) =================
CHK_SENTINEL="$ALERT_STATE_DIR/alert_icecube_chk"
CHK_ESC_SENTINEL="$ALERT_STATE_DIR/alert_icecube_chk_escalate"

if [ -z "$ICECUBE_CHK_IP" ]; then
    :
elif ping -c 1 -W 5 "$ICECUBE_CHK_IP" &> /dev/null; then
    clear_sentinel "$CHK_SENTINEL" chk icecube \
        "IceCube CHK box ($ICECUBE_CHK_IP) is reachable again." silent
    clear_sentinel "$CHK_ESC_SENTINEL" chk_escalate icecube \
        "IceCube CHK box ($ICECUBE_CHK_IP) is reachable again."
else
    fire_sentinel "$CHK_SENTINEL" chk icecube \
        "[FAIL] IceCube CHK box ($ICECUBE_CHK_IP) is unreachable." silent
    # Escalate to email alert if unreachable for over 12 hours
    if [ -n "$(find "$CHK_SENTINEL" -mmin +720 2>/dev/null)" ]; then
        fire_sentinel "$CHK_ESC_SENTINEL" chk_escalate icecube \
            "[FAIL] IceCube CHK box ($ICECUBE_CHK_IP) has been unreachable for over 12 hours."
    fi
fi

# ================= 3. NOTIFICATION =================
RECIPIENT_LIST=$(echo "$EMAIL_RECIPIENTS" | tr ',' ' ')

send_notification $ERROR_FOUND    "$ERROR_MSG"    "ICECUBE MONI ALERT"             "New issues found. Alerts sent via mutt and Slack."
send_notification $RESOLVED_FOUND "$RESOLVED_MSG" "ICECUBE MONI RESOLVED"          "Issues resolved. Notifications sent via mutt and Slack."
send_notification $FOLLOWUP_FOUND "$FOLLOWUP_MSG" "ICECUBE MONI ALERT (24h ongoing)" "24h follow-up sent via mutt and Slack."

# ================= 4. STATUS SUMMARY =================
ACTIVE_SENTINELS=( "$ALERT_STATE_DIR"/alert_* )

if [ -f "${ACTIVE_SENTINELS[0]}" ]; then
    echo "Ongoing known issues (alert already sent, no repeat email):"
    for sentinel in "${ACTIVE_SENTINELS[@]}"; do
        name=$(basename "$sentinel")
        case "$name" in
            alert_icecube_wrlen)         echo "  [WRLEN]     IceCube: WR-LEN switch unreachable" ;;
            alert_icecube_taxi)          echo "  [TAXI]      IceCube: TAXI DAQ unreachable" ;;
            alert_icecube_live)          echo "  [NO DATA]   IceCube: no fresh data written" ;;
            alert_icecube_wrts)          echo "  [WRTS]      IceCube: WR timestamps missing or not matching filename" ;;
            alert_icecube_chk_escalate)  echo "  [CHK 12h+]  IceCube CHK box: unreachable 12+ hours" ;;
            alert_icecube_chk)           echo "  [CHK]       IceCube CHK box: unreachable" ;;
            alert_*_24h)                 ;;  # internal marker, skip display
            *)                           echo "  [UNKNOWN]   $name" ;;
        esac
    done
elif [ $ERROR_FOUND -eq 0 ] && [ $RESOLVED_FOUND -eq 0 ]; then
    echo "IceCube station healthy."
fi
