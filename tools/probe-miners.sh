#!/usr/bin/env bash
# Runs Rigel and lolMiner ~90 s each on the user's Kryptex account and prints
# their HTTP API answers, to write hiveswitch adapters. Stops the HiveOS miner
# during the test and starts it again at the end.
# Usage: bash probe-miners.sh krxXXXX
ACC="${1:?usage: bash probe-miners.sh krxXXXXXX}"
OUT=/tmp/probe
mkdir -p $OUT/rigel $OUT/lol
miner stop
sleep 5

curl -sL https://github.com/rigelminer/rigel/releases/download/1.23.2/rigel-1.23.2-linux.tar.gz \
  | tar xz -C $OUT/rigel --strip-components=1
curl -sL https://github.com/Lolliedieb/lolMiner-releases/releases/download/1.98a/lolMiner_v1.98a_Lin64.tar.gz \
  | tar xz -C $OUT/lol --strip-components=1

echo "== rigel (kawpow / RVN), 90 s"
$OUT/rigel/rigel -a kawpow -o stratum+tcp://rvn.kryptex.network:7031 -u "$ACC/probe" \
  --api-bind 127.0.0.1:40298 > $OUT/rigel.log 2>&1 &
PID=$!
sleep 90
for path in / /stat /summary /api; do
  echo "-- rigel GET $path"
  curl -s -m 5 "127.0.0.1:40298$path" | head -c 4000; echo
done
pkill -f "$OUT/rigel/"; sleep 5; pkill -9 -f "$OUT/rigel/"   # Rigel runs its miner in a child process

echo "== lolMiner (etchash / ETC), 90 s"
$OUT/lol/lolMiner --algo ETCHASH --pool etc.kryptex.network:7033 --user "$ACC/probe" \
  --apiport 40299 > $OUT/lol.log 2>&1 &
PID=$!
sleep 90
for path in / /summary; do
  echo "-- lolMiner GET $path"
  curl -s -m 5 "127.0.0.1:40299$path" | head -c 4000; echo
done
pkill -f "$OUT/lol/"; sleep 5; pkill -9 -f "$OUT/lol/"

echo "== versions / last log lines"
tail -n 5 $OUT/rigel.log; tail -n 5 $OUT/lol.log
pkill -9 -f "$OUT/" 2>/dev/null
miner start
