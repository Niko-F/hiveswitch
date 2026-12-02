#!/usr/bin/env bash
. $MINER_DIR/$CUSTOM_MINER/h-manifest.conf
stats_raw=`curl --connect-timeout 2 --max-time ${API_TIMEOUT:-5} --silent --noproxy '*' http://127.0.0.1:${MINER_API_PORT}/hiveos`
if [[ $? -ne 0 || -z $stats_raw ]]; then
  echo -e "${YELLOW}Failed to read hiveswitch stats from localhost:${MINER_API_PORT}${NOCOLOR}"
else
  khs=`jq -r '.khs // 0' <<< "$stats_raw"`
  stats=`jq -c '.stats' <<< "$stats_raw"`
fi
[[ -z $khs ]] && khs=0
[[ -z $stats ]] && stats="null"
