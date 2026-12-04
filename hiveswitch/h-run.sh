#!/usr/bin/env bash
cd "$(dirname "$0")" || exit 1
. h-manifest.conf

[[ ! -f $CUSTOM_CONFIG_FILENAME ]] && echo -e "${RED}Config ${YELLOW}$CUSTOM_CONFIG_FILENAME${RED} not found${NOCOLOR}" && exit 1
mkdir -p "$(dirname "$CUSTOM_LOG_BASENAME")"

# keep the log across restarts (append), rotate it past 5 MB
LOG="${CUSTOM_LOG_BASENAME}.log"
[[ -f $LOG && $(stat -c %s "$LOG" 2>/dev/null || echo 0) -gt 5242880 ]] && mv -f "$LOG" "$LOG.1"

# shell commands: `hiveswitch --bench-status`, and `hs ...` when no other hs command exists
install_cmd() {  # $1: /usr/local/bin/<name>; only ours (marker line) is ever overwritten
  local f=$1 body
  body=$(printf '#!/bin/sh\n# hiveswitch command (made by h-run.sh)\nexec python3 %s/hiveswitch.py "$@"\n' "$PWD")
  [[ -e $f ]] && ! grep -q "^# hiveswitch command" "$f" 2>/dev/null && return
  [[ -f $f && $(cat "$f") == "$body" ]] && return
  printf '%s\n' "$body" > "$f" && chmod 755 "$f"
}
if [[ -d /usr/local/bin ]]; then
  install_cmd /usr/local/bin/hiveswitch
  other=$(command -v hs 2>/dev/null)
  [[ -z $other || $other == /usr/local/bin/hs ]] && install_cmd /usr/local/bin/hs
fi

python3 -u ./hiveswitch.py --config "$CUSTOM_CONFIG_FILENAME" --api-port "$MINER_API_PORT" 2>&1 | tee -a "$LOG"
