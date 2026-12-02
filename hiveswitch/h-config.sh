#!/usr/bin/env bash
# Sourced by HiveOS before each miner start: saves the flight sheet fields for hiveswitch.py.
# Extra config (CUSTOM_USER_CONFIG) may hold a JSON object, see README.
jq -n \
  --arg url "$CUSTOM_URL" \
  --arg user "$CUSTOM_TEMPLATE" \
  --arg pass "$CUSTOM_PASS" \
  --arg algo "$CUSTOM_ALGO" \
  --arg tls "$CUSTOM_TLS" \
  --arg extra "$CUSTOM_USER_CONFIG" \
  --arg meta "$META" \
  '{flight_sheet: {url: $url, user: $user, pass: $pass, algo: $algo, tls: $tls}, extra: $extra, meta: $meta}' \
  > "$CUSTOM_CONFIG_FILENAME"
