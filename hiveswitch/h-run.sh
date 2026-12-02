#!/usr/bin/env bash
cd "$(dirname "$0")" || exit 1
. h-manifest.conf

[[ ! -f $CUSTOM_CONFIG_FILENAME ]] && echo -e "${RED}Config ${YELLOW}$CUSTOM_CONFIG_FILENAME${RED} not found${NOCOLOR}" && exit 1
mkdir -p "$(dirname "$CUSTOM_LOG_BASENAME")"

# keep the log across restarts (append), rotate it past 5 MB
LOG="${CUSTOM_LOG_BASENAME}.log"
[[ -f $LOG && $(stat -c %s "$LOG" 2>/dev/null || echo 0) -gt 5242880 ]] && mv -f "$LOG" "$LOG.1"

python3 -u ./hiveswitch.py --config "$CUSTOM_CONFIG_FILENAME" --api-port "$MINER_API_PORT" 2>&1 | tee -a "$LOG"
