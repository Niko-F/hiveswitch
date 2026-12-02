#!/usr/bin/env bash
# Builds the HiveOS custom miner archives:
#   dist/hiveswitch-<version>.tar.gz  versioned (used by the self-update)
#   dist/hiveswitch.tar.gz            fixed name, for the install URL
#     https://github.com/Niko-F/hiveswitch/releases/latest/download/hiveswitch.tar.gz
set -euo pipefail
cd "$(dirname "$0")"
VERSION=$(sed -n 's/^CUSTOM_VERSION="\(.*\)"/\1/p' hiveswitch/h-manifest.conf)
PYVER=$(sed -n 's/^VERSION = "\(.*\)"/\1/p' hiveswitch/hiveswitch.py)
[[ "$VERSION" == "$PYVER" ]] || { echo "version mismatch: manifest $VERSION, hiveswitch.py $PYVER" >&2; exit 1; }
mkdir -p dist
tar --owner=0 --group=0 --mode=755 \
    -czf "dist/hiveswitch-${VERSION}.tar.gz" \
    hiveswitch/h-manifest.conf hiveswitch/h-config.sh hiveswitch/h-run.sh hiveswitch/h-stats.sh hiveswitch/hiveswitch.py
cp "dist/hiveswitch-${VERSION}.tar.gz" dist/hiveswitch.tar.gz
echo "dist/hiveswitch-${VERSION}.tar.gz"
echo "dist/hiveswitch.tar.gz"
