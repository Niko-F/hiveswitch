#!/usr/bin/env python3
"""hiveswitch - profit-switching wrapper miner for HiveOS.

Installed as a HiveOS *custom miner*. It runs real miners (KRig, ...) as child
processes, mines the most profitable configured coin, and relays the child's
stats to the HiveOS agent. No HiveOS API token needed, works on free farms.

Standard library only, Python 3.8+ (HiveOS ships 3.10).

  hiveswitch.py --config FILE [--api-port PORT]   # daemon (started by h-run.sh)
  hiveswitch.py --config FILE --rank              # print profitability ranking and exit
"""

import argparse
import collections
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

VERSION = "1.1.17"
USER_AGENT = "hiveswitch/" + VERSION
WTM_COINS_URL = "https://whattomine.com/coins.json"
# BTC price in USD, to show profits in $/day (first answering source wins)
BTC_USD_SOURCES = (  # %(FIAT)s / %(fiat)s: currency code (unit= in Extra config, USD by default)
    ("https://api.coinbase.com/v2/prices/BTC-%(FIAT)s/spot", lambda d, fiat: d["data"]["amount"]),
    ("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=%(fiat)s",
     lambda d, fiat: d["bitcoin"][fiat]),
)
HERE = os.path.dirname(os.path.abspath(__file__))
# Outside the package dir: HiveOS deletes the package dir when (re)installing it.
DATA_DIR = os.environ.get("HIVESWITCH_DATA", os.path.join(os.path.dirname(HERE), "hiveswitch-data"))
RIG_CONF = "/hive-config/rig.conf"
CHILD_API_PORT = 40211

log = logging.getLogger("hiveswitch")

PREFIXES = {"": 1.0, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15, "E": 1e18}


class HiveSwitchError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Miner adapters
# --------------------------------------------------------------------------- #
# Each adapter knows how to download a miner, build its command line and read
# its stats. "stats": "hiveos" means the miner serves GET /hiveos returning
# {"khs": ..., "stats": {...}} already in HiveOS format.

MINERS = {
    "krig": {
        "version": "1.8.2",
        "url": "https://github.com/kryptex/krig-miner/releases/download/v{version}/krig-miner-{version}.hiveos.tar.gz",
        "sha256": "a9ce64bb155856f310aad3f50653920f6325c7a13f4f285cf1b2d8ce426de106",
        "binary": "krig-miner",
        "lib_dir": "lib",
        # krig-miner --help (1.8.2): "--coin pearl (default; aliases: prl, pearlhash)", "quantus (alias: qtc)";
        # "Devfee: 0% on Kryptex pools; 3% minimum on other pools." -> picked on Kryptex pools only
        "algos": ["pearlhash", "quantus"],
        "kryptex_only": True,
        "args": lambda job, port: (["--coin", "quantus"] if job.get("algo") == "quantus" else []) + [
            "--url", job["url"], "--user", job["user"], "--password", job.get("pass") or "x",
            "--api-host", "127.0.0.1", "--api-port", str(port)] + job.get("extra_args", []),
        "stats": "hiveos",
    },
    # Multi-algo miner. On Kryptex pools Pearl and Quantus go to KRig (0 % fee there, 2 % in
    # SRBMiner); force "miner": "srbminer" on a coin to override.
    "srbminer": {
        "version": "3.9.3",
        "url": "https://github.com/doktor83/SRBMiner-Multi/releases/download/{version}/"
               "SRBMiner-Multi-{version_dash}-Linux.tar.gz",
        "sha256": "cd0643aa09052229e6238b7121b3384b329b1d9757b735047c923d71ddbd2476",
        "binary": "SRBMiner-MULTI",
        "lib_dir": None,
        # GPU algorithms of SRBMiner-MULTI 3.9.2 (README table, AMD/NVIDIA columns); 3.9.3 only adds neb (AMD)
        "algos": ["progpow_epic", "evrprogpow", "qhash", "autolykos2", "kawpow", "etchash", "ethash", "fishhash",
                  "progpow_zano", "firopow", "meowpow", "xelishashv3", "heavyhash", "blake3_decred", "phihash",
                  "oggpow", "verthash", "xhash", "sha256d_csd", "cryptonight_gpu", "quantus", "noid",
                  "pearlhash"],
        "args": lambda job, port: ["--algorithm", job["algo"]] + srb_pool_args(job) + [
            "--disable-cpu", "--api-enable", "--api-port", str(port)] + job.get("extra_args", []),
        "stats": "srbminer",
    },
    # NVIDIA only. Algorithms and options from the Rigel 1.23.2 README and example scripts.
    "rigel": {
        "version": "1.23.2",
        "url": "https://github.com/rigelminer/rigel/releases/download/{version}/rigel-{version}-linux.tar.gz",
        "sha256": "eae492ffb64aeb4ab4ba7e66631567984a31d5adb1ef547bda6601aee1793f0d",
        "binary": "rigel",
        "lib_dir": None,
        "algos": ["abelian", "alephium", "autolykos2", "etchash", "ethash", "fishhash", "karlsenhashv2", "kawpow",
                  "nexapow", "octopus", "progpowz", "sha256ton", "sha3x", "sha512256d", "xelishashv3"],
        "args": lambda job, port: rigel_args(job, port),
        "stats": "rigel",
        "nvidia_only": True,
    },
    # NVIDIA and AMD. Algorithm names from the lolMiner 1.98a example scripts and README.
    "lolminer": {
        "version": "1.98a",
        "url": "https://github.com/Lolliedieb/lolMiner-releases/releases/download/{version}/"
               "lolMiner_v{version}_Lin64.tar.gz",
        "sha256": "0b8078299654a12846e4967f1db3506409cfb8b1031687a910965d1a99c6f270",
        "binary": "lolMiner",
        "lib_dir": None,
        "algos": ["alephium", "autolykos2", "etchash", "ethash", "fishhash", "zelhash", "karlsenhashv2", "nexapow",
                  "octopus", "pyrinhashv2", "sha512256d", "ubqhash", "sha3x", "ethashb3"],
        "args": lambda job, port: lolminer_args(job, port),
        "stats": "lolminer",
    },
    # NVIDIA and AMD, closed source. github.com/0xHashRaptor/ForgeMiner release v2.1.4 (2026-12-06),
    # asset ForgeMiner-2.1.4.tar.gz (the HiveOS package: ForgeMiner/2.1.4/forge + neb-datasets.bin),
    # sha256 as published in the release's "Checksums (sha256)" and GitHub's digest; checked on rig2.
    # Only with miner=forge (opt-in): on rig2, Quantus on Kryptex 1.918 GH/s vs 1.83 for KRig at the
    # same OC, ~4 % CPU vs ~314 %; Pearl about even once its 1 % fee is counted.
    "forge": {
        "version": "2.1.4",
        "url": "https://github.com/0xHashRaptor/ForgeMiner/releases/download/v{version}/ForgeMiner-{version}.tar.gz",
        "sha256": "266f3a1ca1e3f29d00eb86bc5905af28d4a2682f1bc689ad99479e1ac6859684",
        "binary": "forge",
        "lib_dir": None,
        # as its HiveOS h-run.sh: FORGE_SMI, "under the miner screen the spawn env may not resolve
        # nvidia-smi through PATH, which would report zero for temperatures, clocks, fans and power"
        "env": lambda binary: {"FORGE_CUBIN": os.path.dirname(binary),
                               "FORGE_SMI": shutil.which("nvidia-smi") or "/usr/bin/nvidia-smi"},
        # its terminal-restore codes reached the log even with --plain: every miner's output is cleaned now
        "algos": ["pearlhash", "quantus"],
        "opt_in": True,
        "args": lambda job, port: forge_args(job, port),
        "stats": "forge",
    },
}

# Developer fee (%) per miner and algo, from the official READMEs (read 2026-12-03). Deducted
# from the profit of a coin, like the pool fee; an algo missing here counts 0 (fee not published
# for that name). KRig: see miner_fee_pct.
MINER_FEES = {
    # SRBMiner-MULTI README, ALGORITHMS table ("[0.85%]")
    "srbminer": {"kawpow": 0.85, "xelishashv3": 1.5, "progpow_epic": 0.85, "progpow_zano": 0.85,
                 "evrprogpow": 0.85, "firopow": 0.85, "meowpow": 0.85, "autolykos2": 1.0, "etchash": 0.65,
                 "ethash": 0.65, "fishhash": 0.0, "qhash": 1.5, "heavyhash": 0.85, "blake3_decred": 1.0,
                 "phihash": 0.85, "oggpow": 0.85, "verthash": 1.0, "xhash": 3.0, "sha256d_csd": 1.0,
                 "cryptonight_gpu": 0.85, "quantus": 2.0, "noid": 2.0, "pearlhash": 2.0},
    # Rigel README, "Supported algorithms" table, "Fee" column
    "rigel": {"abelian": 1.0, "alephium": 0.7, "autolykos2": 1.0, "etchash": 0.7, "ethash": 0.7, "fishhash": 1.0,
              "karlsenhashv2": 1.0, "kawpow": 1.0, "nexapow": 2.0, "octopus": 2.0, "progpowz": 1.0,
              "sha256ton": 1.0, "sha3x": 1.0, "sha512256d": 1.0, "xelishashv3": 2.0},
    # lolMiner README "Fee %" table (rows Alephium, Autolykos V2, Etchash, Ethash (ETHW), Ironfish,
    # KarlsenV2, Nexa, Octopus, PyrinV2, Radiant, Sha3X, Rethereum); zelhash "1.0 / 1.5" unexplained
    # there: the higher one; ubqhash not listed
    # ForgeMiner README "DEV FEE": "Pearl 1%   Quantus 1%", same on every pool
    "forge": {"pearlhash": 1.0, "quantus": 1.0},
    "lolminer": {"alephium": 0.75, "autolykos2": 1.5, "etchash": 0.7, "ethash": 0.7, "fishhash": 1.0,
                 "zelhash": 1.5, "karlsenhashv2": 1.0, "nexapow": 2.0, "octopus": 2.0, "pyrinhashv2": 1.0,
                 "sha512256d": 0.75, "sha3x": 1.0, "ethashb3": 1.0},
}
KRIG_FEE_ELSEWHERE = 3.0  # krig-miner --help 1.8.2: "Devfee: 0% on Kryptex pools; 3% minimum on other pools."


def miner_fee_pct(miner, algo, url):
    """Developer fee (%) a miner takes on an algo and pool."""
    if miner == "krig":
        return 0.0 if is_kryptex(url or "") else KRIG_FEE_ELSEWHERE
    return MINER_FEES.get(miner, {}).get((algo or "").lower(), 0.0)


def coin_miner_fee(c):
    """A coin's miner fee (%): miner_fee= from Extra config, else the miner's published fee."""
    if c.get("miner_fee_pct") is not None:
        return float(c["miner_fee_pct"])
    return miner_fee_pct(c.get("miner"), c.get("algo"), c.get("url"))

# coins Rigel wants named with --coin (README: "Supported coins")
RIGEL_COINS = {"kawpow": ("RVN", "QUAI", "XNA"), "ethash": ("ETHW", "OCTA", "XPB"), "autolykos2": ("ERG",)}
LOLMINER_ALGOS = {"alephium": "ALEPH", "autolykos2": "AUTOLYKOS2", "etchash": "ETCHASH", "ethash": "ETHASH",
                  "fishhash": "FISHHASH", "zelhash": "FLUX", "karlsenhashv2": "KARLSENV2", "nexapow": "NEXA",
                  "octopus": "OCTOPUS", "pyrinhashv2": "PYRINV2", "sha512256d": "RADIANT", "ubqhash": "UBQHASH",
                  "sha3x": "SHA3X", "ethashb3": "ETHASHB3"}


def forge_args(job, port):
    """ForgeMiner 2.1.3 --help: "--algorithm <algo> --pool <host:port> --wallet <addr> [--worker <name>]";
    TLS with an ssl:// prefix; --oc-keep, or it resets the clocks hiveswitch set when it exits."""
    host, tls = split_pool_url(job["url"])
    user = job["user"]
    worker = None
    if "/" in user:  # Kryptex "krxXXXX/worker": tested on rig2 as --wallet krxXXXX --worker worker
        user, worker = user.split("/", 1)
    args = ["--algorithm", job["algo"], "--pool", ("ssl://" if tls else "") + host, "--wallet", user]
    if worker:
        args += ["--worker", worker]
    return args + ["--password", job.get("pass") or "x", "--api-bind", "127.0.0.1:%d" % port,
                   "--oc-keep", "--plain"] + job.get("extra_args", [])


def rigel_args(job, port):
    url = job["url"] if "://" in job["url"] else "stratum+tcp://" + job["url"]
    args = ["-a", job["algo"], "-o", url, "-u", job["user"]]
    if job.get("key") in RIGEL_COINS.get(job["algo"], ()):
        args += ["--coin", job["key"].lower()]
    if job.get("pass") and job["pass"] != "x":
        args += ["-p", job["pass"]]
    # hiveswitch restarts the miner itself; Rigel's watchdog would leave a child process behind
    return args + ["--api-bind", "127.0.0.1:%d" % port, "--no-tui", "--no-watchdog"] + job.get("extra_args", [])


def lolminer_args(job, port):
    host, tls = split_pool_url(job["url"])
    args = ["--algo", LOLMINER_ALGOS[job["algo"]], "--pool", host, "--user", job["user"]]
    if tls:
        args += ["--tls", "on"]
    if job.get("pass"):
        args += ["--pass", job["pass"]]
    # "--watchdog exit": exit on a crashed card (recommended for NVIDIA), hiveswitch restarts it
    return args + ["--apihost", "127.0.0.1", "--apiport", str(port), "--watchdog", "exit"] + job.get("extra_args", [])


def split_pool_url(url):
    """'stratum+ssl://host:port' -> ('host:port', True)."""
    m = re.match(r"^\s*(?:([a-z0-9+]+)://)?(.+?)\s*$", url or "", re.I)
    scheme = (m.group(1) or "").lower()
    return m.group(2), ("ssl" in scheme or "tls" in scheme)


def pool_reachable(url, timeout=5):
    """True if the pool's host resolves and its port accepts a TCP connection (nothing is sent).
    Tells a network outage from a miner that cannot hash (rig2, 2026-12-05: an Ethernet link that
    kept dropping made a dev fee slot look like an unsupported GPU)."""
    hostport, _ = split_pool_url(url)
    host, _, port = (hostport or "").rpartition(":")
    try:
        socket.create_connection((host.strip("[]"), int(port)), timeout).close()
        return True
    except (OSError, ValueError):
        return False


def srb_pool_args(job):
    host, tls = split_pool_url(job["url"])
    args = ["--pool", host, "--wallet", job["user"], "--password", job.get("pass") or "x"]
    if tls:
        args += ["--tls", "true"]
    return args


def parse_srb_stats(d):
    """SRBMiner-MULTI API JSON -> (khs, HiveOS stats dict without temps/fans)."""
    algo = (d.get("algorithms") or [{}])[0]
    gpu = (algo.get("hashrate") or {}).get("gpu") or {}
    ids = sorted(int(k[3:]) for k in gpu if k.startswith("gpu") and k[3:].isdigit())
    hs = [float(gpu.get("gpu%d" % i) or 0) for i in ids]
    total = float(gpu.get("total") or sum(hs))
    devices = {}
    for dev in d.get("gpu_devices") or []:
        devices[dev.get("id", dev.get("device_id"))] = dev
    bus = [devices.get(i, {}).get("bus_id") for i in ids]
    shares = algo.get("shares") or {}
    # report in kH/s like KRig: HiveOS mis-renders per-GPU values above ~1e12 with hs_units "hs"
    stats = {"hs": [round(h / 1000.0, 3) for h in hs], "hs_units": "khs", "ar": [int(shares.get("accepted") or 0), int(shares.get("rejected") or 0)]}
    if all(b is not None for b in bus):
        stats["bus_numbers"] = bus
    return total / 1000.0, stats


def parse_rigel_stats(d):
    """Rigel API JSON -> (khs, HiveOS stats). Hashrates are in H/s, pci_address is hex 'BUS:DEV'."""
    algo = d.get("algorithm") or next(iter(d.get("hashrate") or {}), "")
    total = float((d.get("hashrate") or {}).get(algo) or 0)
    devs = [x for x in d.get("devices") or [] if x.get("selected", True)]
    hs = [float((x.get("hashrate") or {}).get(algo) or 0) for x in devs]
    stats = {"hs": [round(h / 1000.0, 3) for h in hs], "hs_units": "khs"}
    try:
        stats["bus_numbers"] = [int(str(x.get("pci_address", "")).split(":")[0], 16) for x in devs]
    except ValueError:
        pass
    mon = [x.get("monitoring_info") or {} for x in devs]
    if mon and all("core_temperature" in m for m in mon):
        stats["temp"] = [int(m.get("core_temperature") or 0) for m in mon]
        stats["fan"] = [int(m.get("fan_speed") or 0) for m in mon]
    sol = (d.get("solution_stat") or {}).get(algo) or {}
    stats["ar"] = [int(sol.get("accepted") or 0), int(sol.get("rejected") or 0)]
    return (total or sum(hs)) / 1000.0, stats


def parse_lolminer_stats(d):
    """lolMiner API JSON -> (khs, HiveOS stats). Values x Performance_Factor = H/s, PCIE_Address is decimal."""
    algo = (d.get("Algorithms") or [{}])[0]
    factor = float(algo.get("Performance_Factor") or 1)
    hs = [float(x or 0) * factor for x in algo.get("Worker_Performance") or []]
    total = float(algo.get("Total_Performance") or 0) * factor or sum(hs)
    stats = {"hs": [round(h / 1000.0, 3) for h in hs], "hs_units": "khs",
             "ar": [int(algo.get("Total_Accepted") or 0), int(algo.get("Total_Rejected") or 0)]}
    workers = d.get("Workers") or []
    try:
        if len(workers) == len(hs):
            stats["bus_numbers"] = [int(str(w.get("PCIE_Address", "")).split(":")[0]) for w in workers]
    except ValueError:
        pass
    return total / 1000.0, stats


def parse_forge_stats(d):
    """ForgeMiner GET /summary -> (khs, HiveOS stats). "hashrate" in H/s ("hashrate_mhs" in MH/s),
    gpus[].pci_bus decimal, "stale" apart from "rejected": counted as rejected here, since a stale
    share is not paid either (5 stale / 89 in the rig2 test, 0 rejected)."""
    gpus = d.get("gpus") or []
    hs = [float(g.get("hashrate") or 0) for g in gpus]
    total = float(d.get("hashrate") or 0) or sum(hs)
    stats = {"hs": [round(h / 1000.0, 3) for h in hs], "hs_units": "khs",
             "ar": [int(d.get("accepted") or 0), int(d.get("rejected") or 0) + int(d.get("stale") or 0)]}
    if gpus and all(isinstance(g.get("pci_bus"), int) for g in gpus):
        stats["bus_numbers"] = [g["pci_bus"] for g in gpus]
    return total / 1000.0, stats


def gpu_shares(kind, d):
    """Per-GPU share counters from a miner's API answer, for the OC tuning: {"bus": [PCI bus],
    "rej": [shares the pool rejected], "err": [shares the GPU computed wrong, or None when the
    miner does not count them]}, or None. Fields read on rig2 (2026-12-04):
      KRig 1.8.2 GET /: devices[].pci_address "03:00.0" (hex bus), algorithms[0].shares
        {accepted, stale, rejected} (stale apart: pool latency, not the GPU);
      SRBMiner 3.9.2 GET /: gpu_devices[].{id, bus_id}, algorithms[0].gpu_rejected_shares.gpuN and
        gpu_compute_errors.gpuN (no stale count: its rejected include stale shares);
      Rigel 1.23.2 GET /: devices[].pci_address "03:0" (hex bus), solution_stat.<algo>.{accepted,
        rejected, invalid}."""
    try:
        if kind == "krig":
            devs = d.get("devices") or []
            sh = [((x.get("algorithms") or [{}])[0].get("shares") or {}) for x in devs]
            return {"bus": [int(str(x["pci_address"]).split(":")[0], 16) for x in devs],
                    "acc": [int(x.get("accepted") or 0) for x in sh],
                    "rej": [int(x.get("rejected") or 0) for x in sh], "err": None}
        if kind == "srbminer":
            algo = (d.get("algorithms") or [{}])[0]
            ids = [x["id"] for x in d.get("gpu_devices") or []]
            rej, err = algo.get("gpu_rejected_shares") or {}, algo.get("gpu_compute_errors")
            acc = algo.get("gpu_accepted_shares") or {}
            return {"bus": [int(x["bus_id"]) for x in d.get("gpu_devices") or []],
                    "acc": [int(acc.get("gpu%d" % i) or 0) for i in ids],
                    "rej": [int(rej.get("gpu%d" % i) or 0) for i in ids],
                    "err": [int(err.get("gpu%d" % i) or 0) for i in ids] if isinstance(err, dict) else None}
        if kind == "rigel":
            algo = d.get("algorithm")
            devs = [x for x in d.get("devices") or [] if x.get("selected", True)]
            sol = [((x.get("solution_stat") or {}).get(algo) or {}) for x in devs]
            return {"bus": [int(str(x["pci_address"]).split(":")[0], 16) for x in devs],
                    "acc": [int(x.get("accepted") or 0) for x in sol],
                    "rej": [int(x.get("rejected") or 0) for x in sol],
                    "err": [int(x.get("invalid") or 0) for x in sol]}
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return None
    return None


# --------------------------------------------------------------------------- #
# Developer fee
# --------------------------------------------------------------------------- #
# hiveswitch is free; it keeps DEV_FEE_PCT of mining time for its developer.
# Every DEV_FEE_PERIOD_SEC of mining, the miner is restarted for a short slot on the
# developer's account, then goes back to the user's coin. The slot timer starts
# only once the miner reports hashrate, and the fee is announced in the log and
# on /status. See README "Developer fee".

DEV_FEE_PCT = 1.0
DEV_FEE_PERIOD_SEC = 2 * 3600  # one slot every 2 h: fewer miner restarts (each costs ~25 s)
# The slot mines the user's own coin, with the same miner, algo and server: never another algo.
# Kryptex coins with auto-convert go to the developer's krx account (pool.kryptex.com, 2026-12-04:
# auto-convert "Yes" on every coin of KRYPTEX_COINS but QUAI, "Coming soon": QUAI pays only to a
# QUAI wallet); zpool algos are paid in BTC to DEV_FEE_ZPOOL_ADDRESS. Any other coin: no fee slot.
DEV_FEE_KRYPTEX_ACCOUNT = "krxX3QVP4R"
# Fee worker name: "hsf" + 8 random hex digits drawn once per rig and kept in state.json, so the
# developer's pool account lists each rig apart, without its name or wallet. Kryptex worker names:
# at most 32 characters, Latin letters and digits (pool.kryptex.com/articles/mining-manual-en).
DEV_FEE_WORKER_DEFAULT = "hiveswitch"
DEV_FEE_ZPOOL_ADDRESS = "bc1qyth27dcevzh95tp8yvca0khkr34jddyyfnkjyw"
DEV_FEE_ROUTES_TEXT = "same coin, miner and server: Kryptex coins with auto-convert, zpool algos; none on other coins"


def new_fee_worker():
    return "hsf" + os.urandom(4).hex()


def dev_fee_job(coin, worker=DEV_FEE_WORKER_DEFAULT):
    """Miner job for a fee slot while the user mines `coin`, or None when that coin has no fee
    route (the slot never switches the user to another algo). `worker`: this rig's fee worker name."""
    if not (coin.get("miner") and coin.get("url")):
        return None
    if coin.get("source") == "zpool":
        user, pw = DEV_FEE_ZPOOL_ADDRESS, "c=BTC,ID=%s" % worker
    else:
        host = split_pool_url(coin["url"])[0].split(":")[0].lower()
        if not host.endswith(".kryptex.network") or host.startswith("quai"):
            return None
        user, pw = "%s/%s" % (DEV_FEE_KRYPTEX_ACCOUNT, worker), "x"
    return {"key": "DEVFEE", "miner": coin["miner"], "algo": coin.get("algo"), "url": coin["url"],
            "user": user, "pass": pw, "extra_args": list(coin.get("extra_args") or [])}


class DevFeeLedger(object):
    """Fee time owed, persisted in state so restarts neither skip nor double it."""

    def __init__(self, state, pct=DEV_FEE_PCT, period=DEV_FEE_PERIOD_SEC):
        self.s = state.setdefault("devfee", {"owed": 0.0, "paid": 0.0, "slots": 0})
        self.ratio = pct / (100.0 - pct)
        self.slot = period * pct / 100.0

    def accrue(self, user_seconds):
        self.s["owed"] += max(0.0, user_seconds) * self.ratio

    def due(self):
        return self.s["owed"] >= self.slot

    def pay(self, seconds, slot_done=True):
        """Pays fee time; a long slot is paid as it is mined (slot_done=False), so a slot cut short
        (restart, miner crash) is never mined twice."""
        self.s["owed"] = max(0.0, self.s["owed"] - seconds)
        self.s["paid"] += seconds
        if slot_done:
            self.s["slots"] += 1


# --------------------------------------------------------------------------- #
# Pure helpers (unit tested)
# --------------------------------------------------------------------------- #

def parse_hashrate(text):
    """'520 TH/s' -> 5.2e14 (H/s). Accepts '130T', '1.2 GH', '800 kH/s', '42'."""
    m = re.match(r"^\s*([0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?)\s*([kKmMgGtTpPeE]?)\s*(?:[hH])?\s*(?:/\s*[sS])?\s*$",
                 str(text))
    if not m:
        raise ValueError("invalid hashrate: %r (expected e.g. '520 TH/s')" % text)
    return float(m.group(1)) * PREFIXES[m.group(2).upper()]


def fmt_hashrate(hs):
    for unit, f in (("PH/s", 1e15), ("TH/s", 1e12), ("GH/s", 1e9), ("MH/s", 1e6), ("kH/s", 1e3)):
        if hs >= f:
            return "%.2f %s" % (hs / f, unit)
    return "%.0f H/s" % hs


def fetch_btc_usd(fiat="usd"):
    """BTC price in USD (or in another currency: fiat="eur"), or None if no source answers."""
    for url, pick in BTC_USD_SOURCES:
        url = url % {"FIAT": fiat.upper(), "fiat": fiat.lower()}
        try:
            price = float(pick(http_get_json(url, timeout=10), fiat.lower()))
            if price > 0:
                return price
        except Exception as e:
            log.debug("BTC price from %s: %s", url, e)
    return None


def fmt_age(sec):
    """3700 -> '1 h', 200000 -> '2 d'."""
    sec = max(0, sec)
    if sec >= 86400:
        return "%d d" % round(sec / 86400)
    if sec >= 3600:
        return "%d h" % round(sec / 3600)
    return "%d min" % max(1, round(sec / 60))


# Profit display (unit= and period= in Extra config). Profits are BTC/day inside hiveswitch.
FIATS = {"usd": "$", "eur": "\u20ac", "gbp": "\u00a3", "chf": " CHF", "cad": " CAD", "aud": " AUD"}
UNIT_WORDS = dict({k: k for k in FIATS}, **{"$": "usd", "\u20ac": "eur", "\u00a3": "gbp", "dollar": "usd",
                                            "euro": "eur", "btc": "btc", "sat": "sat", "sats": "sat",
                                            "satoshi": "sat"})
PERIODS = {"h": (1 / 24.0, "h", "hour"), "d": (1.0, "d", "day"), "w": (7.0, "w", "week"),
           "m": (30.0, "mo", "month")}
PERIOD_WORDS = {"h": "h", "hour": "h", "hourly": "h", "d": "d", "day": "d", "daily": "d", "w": "w",
                "week": "w", "weekly": "w", "m": "m", "mo": "m", "month": "m", "monthly": "m"}


class Units:
    """How profits are shown: unit usd/eur/gbp/chf/cad/aud (BTC price in that currency), btc or
    sat; period h/d/w/m (month = 30 days). The fiat currency (USD with btc/sat) is also the
    currency of power_cost."""

    def __init__(self, unit="usd", period="d"):
        u = UNIT_WORDS.get(str(unit or "usd").strip().lower())
        if not u:
            raise HiveSwitchError("unit %r: expected %s, btc or sat" % (unit, ", ".join(FIATS)))
        p = PERIOD_WORDS.get(str(period or "d").strip().lower())
        if not p:
            raise HiveSwitchError("period %r: expected h, d, w or m (hour, day, week, month)" % period)
        self.unit, self.period = u, p
        self.fiat = u if u in FIATS else "usd"
        self.factor, self.short, self.long = PERIODS[p]

    def fiat_amount(self, v):
        """An amount in the fiat currency: '7.03$', '0.293\u20ac', '7.03 CHF'."""
        return ("%.2f" % v if abs(v) >= 0.995 or v == 0 else "%.3f" % v) + FIATS[self.fiat]

    def crypto(self, btc_day, short=False):
        """'0.00012359 BTC/day', '12359 sat/d'."""
        v = btc_day * self.factor
        per = self.short if short else self.long
        if self.unit == "sat":
            return "%.0f sat/%s" % (v * 1e8, per)
        return "%.8f BTC/%s" % (v, per)

    def money(self, btc_day, price, short=False):
        """Profit in the chosen unit and period: '7.03$/day' (short: '7.03$/d'); in BTC without a price."""
        if self.unit in FIATS and price:
            return "%s/%s" % (self.fiat_amount(btc_day * self.factor * price), self.short if short else self.long)
        return self.crypto(btc_day, short)


DEFAULT_UNITS = Units()


def ranking_lines(ranking, current=None, units=DEFAULT_UNITS):
    """Text ranking: '#1 PRL 4.12$/day (0.00013782 BTC/day) Hash: 503.10 TH/s'."""
    revs = sorted(ranking["revs"].items(), key=lambda kv: -kv[1])
    price = ranking.get("btc_usd")
    lines = []
    top = revs[0][1] if revs else 0
    width = max([len(k) for k, _ in revs] + [3])
    fiat = units.unit in FIATS and price
    for i, (key, btc) in enumerate(revs, 1):
        money = (units.money(btc, price) + " ") if fiat else ""
        delta = "(%+.0f%%) " % ((btc / top - 1) * 100) if i > 1 and top > 0 else ""
        hs = ranking.get("hashrates", {}).get(key)
        line = "#%d %-*s %s%s(%s) Hash: %s" % (i, width, key, money, delta, units.crypto(btc),
                                               fmt_hashrate(hs) if hs else "?")
        det = (ranking.get("detail") or {}).get(key) or {}
        if det.get("mfee"):
            line += ", miner fee %g %%" % det["mfee"]
        if det.get("rej"):
            line += ", rejected %.1f %%" % (det["rej"] * 100)
        if det.get("w"):
            line += ", %s%d W" % ("~" if det.get("w_est") else "", det["w"])
            if det.get("power_btc") and price:
                line += " (-%s)" % units.fiat_amount(det["power_btc"] * units.factor * price)
        if key == current:
            line += "  <- mining"
        lines.append(line)
    if ranking.get("skipped"):
        lines.append("Not compared (no hashrate yet, or no profitability data): " + ", ".join(ranking["skipped"]))
    return lines


def profit_history_lines(hist, coin, hourly=False, units=DEFAULT_UNITS):
    """Text history of a coin's profitability from state["profit_hist"]: one line per day
    (average, change against the day before), and with hourly=True every hour of the last 48 h."""
    rows = [e for e in hist if coin in (e.get("btc") or {})]
    if not rows:
        return ["No history for %s yet (one point per hour)." % coin]
    fiat = units.unit in FIATS

    def price(e):  # BTC price of that hour, if it was taken in the currency shown now
        return e.get("usd") if fiat and e.get("fiat", "usd") == units.fiat else None
    out = ["%s profitability, day averages (%s at your hashrate%s):" % (
        coin, units.crypto(0).split(" ", 1)[1],
        "; %s at each hour's BTC price" % FIATS[units.fiat].strip() if fiat else "")]
    days, order = {}, []
    for e in rows:
        d = time.strftime("%Y-%m-%d", time.localtime(e["t"]))
        if d not in days:
            days[d] = []
            order.append(d)
        days[d].append(e)
    prev = None
    for d in order:
        es = days[d]
        btc = sum(e["btc"][coin] for e in es) / len(es)
        vals = [e["btc"][coin] * price(e) for e in es if price(e)]
        money = "%s  " % units.money(sum(vals) / len(vals), 1.0) if vals else ""
        change = "  %+.1f %% vs day before" % ((btc / prev - 1) * 100) if prev else ""
        out.append("  %s  %s%s  (%d h)%s" % (d, money, units.crypto(btc), len(es), change))
        prev = btc
    if hourly:
        out.append("")
        out.append("Every hour, last 48 h:")
        last = rows[-1]["t"]
        for e in rows:
            if e["t"] < last - 48 * 3600:
                continue
            v = e["btc"][coin]
            out.append("  %s  %s%s%s%s%s" % (
                time.strftime("%m-%d %H:%M", time.localtime(e["t"])),
                "%s  " % units.money(v, price(e)) if price(e) else "", units.crypto(v),
                "  BTC %d%s" % (price(e), FIATS[units.fiat]) if price(e) else "",
                "  %s" % fmt_hashrate(e["hs"]) if e.get("hs") and e.get("mining") == coin else "",
                "  (mining %s)" % e["mining"] if e.get("mining") and e.get("mining") != coin else ""))
    return out


def daily_revenue(coin, hashrate, fee_pct=0.0):
    """Return (coins_per_day, btc_per_day) for a WhatToMine coin entry, or None."""
    try:
        nethash = float(coin["nethash"])
        block_time = float(coin["block_time"])
        block_reward = float(coin["block_reward"])
        rate = float(coin["exchange_rate"])  # in BTC for WhatToMine altcoins
    except (KeyError, TypeError, ValueError):
        return None
    if nethash <= 0 or block_time <= 0:
        return None
    coins_day = hashrate / nethash * 86400.0 / block_time * block_reward
    coins_day *= 1.0 - fee_pct / 100.0
    return coins_day, coins_day * rate


REJECT_MIN_SHARES = 30   # shares counted before the rejected ratio of a coin is used
REJECT_WINDOW = 1000     # counts scaled down above this: the ratio follows recent mining


def add_shares(m, acc, rej):
    """Add accepted/rejected shares to a coin's measurement, as a decaying window."""
    a, r = m.get("acc", 0.0) + max(0, acc), m.get("rej", 0.0) + max(0, rej)
    if a + r > REJECT_WINDOW:
        k = REJECT_WINDOW / float(a + r)
        a, r = a * k, r * k
    m["acc"], m["rej"] = round(a, 2), round(r, 2)


def reject_ratio(m):
    """Rejected share ratio (0..1) of a coin's measurement, 0 until REJECT_MIN_SHARES shares."""
    if not m:
        return 0.0
    a, r = float(m.get("acc") or 0), float(m.get("rej") or 0)
    return r / (a + r) if a + r >= REJECT_MIN_SHARES else 0.0


def power_cost_btc(watts, usd_kwh, btc_usd):
    """Electricity cost per day in BTC."""
    return watts * 24 / 1000.0 * usd_kwh / btc_usd


def clear_candidate(state):
    state.pop("candidate", None)
    state.pop("candidate_since", None)


BIG_GAIN_PCT = 100.0        # best coin earns at least twice as much: short confirm, no minimum hold
BIG_GAIN_CONFIRM_MIN = 5


def decide(current, revenues, state, now, threshold_pct, confirm_min, hold_min):
    """Decide whether to switch. Returns (target_or_None, reason). Mutates state."""
    if not revenues:
        return None, "no profitability data"
    best = max(revenues, key=revenues.get)
    if current is None:
        return best, "start on %s" % best
    if current not in revenues:
        return None, "no profitability data for current coin %s, staying" % current
    if best == current:
        clear_candidate(state)
        return None, "%s is the most profitable" % current

    cur_rev = revenues[current]
    # profit can be negative once the power cost is deducted
    gain_pct = float("inf") if cur_rev == 0 else (revenues[best] - cur_rev) / abs(cur_rev) * 100.0
    if gain_pct < threshold_pct:
        clear_candidate(state)
        return None, "%s only +%.1f%% vs %s (threshold %.1f%%)" % (best, gain_pct, current, threshold_pct)

    if state.get("candidate") != best:
        state["candidate"] = best
        state["candidate_since"] = now
    waited = (now - state["candidate_since"]) / 60.0
    big = gain_pct >= BIG_GAIN_PCT  # e.g. a coin mined by mistake: do not wait an hour to leave it
    if big:
        confirm_min = min(confirm_min, BIG_GAIN_CONFIRM_MIN)
    if waited < confirm_min:
        return None, "%s +%.1f%% vs %s, confirming (%.0f/%d min)" % (best, gain_pct, current, waited, confirm_min)

    last = state.get("last_switch")
    if not big and last is not None and (now - last) / 60.0 < hold_min:
        return None, "%s +%.1f%% but holding %s (min hold %d min)" % (best, gain_pct, current, hold_min)

    return best, "%s +%.1f%% vs %s for %.0f min" % (best, gain_pct, current, waited)


# our algo name -> WhatToMine "algorithm", to pick the right coin when tickers collide
WTM_ALGOS = {"pearlhash": "pearl", "progpow_epic": "progpow", "evrprogpow": "evrprogpow", "qhash": "qhash",
             "autolykos2": "autolykos", "kawpow": "kawpow", "etchash": "etchash", "ethash": "ethash",
             "progpow_zano": "progpowz", "firopow": "firopow", "meowpow": "meowpow", "fishhash": "fishhash",
             "xelishashv3": "xelishashv3", "heavyhash": "heavyhash", "verthash": "verthash",
             "progpowz": "progpowz", "nexapow": "nexapow", "octopus": "octopus", "abelian": "abelhash",
             "karlsenhashv2": "karlsenhashv2", "alephium": "blake3", "sha3x": "sha3x",
             "sha512256d": "sha512256d", "kheavyhash": "kheavyhash", "zelhash": "zelhash",
             "blake3_decred": "blake3dcr", "cryptonight_gpu": "cryptonightgpu", "quantus": "qpow"}


def find_wtm_coin(wtm, key, coin):
    """WhatToMine entry for a coin: by wtm_name, else by ticker (+ algorithm if ambiguous)."""
    if coin.get("wtm_name"):
        return wtm.get(coin["wtm_name"])
    matches = [v for v in wtm.values() if str(v.get("tag", "")).upper() == key]
    if len(matches) > 1:
        algo = WTM_ALGOS.get((coin.get("algo") or "").lower())
        matches = [v for v in matches if str(v.get("algorithm", "")).lower() == algo]
    return matches[0] if len(matches) == 1 else None


def wtm_is_coin(name, e):
    """False for WhatToMine entries that are not coins: the NiceHash marketplace prices
    ("Nicehash-Ethash", "Nicehash-KawPow", ... tag NICEHASH, block_reward 1, difficulty 1)."""
    return str(e.get("tag", "")).upper() != "NICEHASH" and not str(name).lower().startswith("nicehash")


def wtm_top_unknown(wtm, configured, top=10):
    """Coins of WhatToMine's top `top` (by btc_revenue, WhatToMine's reference rig) that are not
    in the config: [(rank, wtm key, entry, our algo or None if no supported miner)]."""
    rows = []
    for name, e in wtm.items():
        if not wtm_is_coin(name, e):
            continue
        try:
            rows.append((float(e.get("btc_revenue") or 0), name, e))
        except (TypeError, ValueError):
            continue
    rows.sort(key=lambda r: -r[0])
    out = []
    for rank, (_, name, e) in enumerate(rows[:top], 1):
        if name in configured:
            continue
        walgo = str(e.get("algorithm", "")).lower()
        algo = next((a for a, w in sorted(WTM_ALGOS.items()) if w == walgo and pick_miner(a)), None)
        out.append((rank, name, e, algo))
    return out


KRYPTEX_HOST_RE = re.compile(r"^(?P<pre>(?:[a-z0-9+]+://)?)(?P<coin>[a-z0-9]+(?:-[a-z0-9]{5,})*)(?:-[a-z]{2,4})?"
                             r"\.kryptex\.network(?P<rest>:\d+)$", re.I)


def kryptex_backups(url):
    """Backup URLs for a Kryptex pool URL: the global host and the EU/US regions, minus the URL itself."""
    m = KRYPTEX_HOST_RE.match(url or "")
    if not m:
        return []
    out = []
    for suffix in ("", "-eu", "-us"):
        u = "%s%s%s.kryptex.network%s" % (m.group("pre"), m.group("coin").lower(), suffix, m.group("rest"))
        if u.lower() != url.lower() and u not in out:
            out.append(u)
    return out


def substitute(text, worker):
    return str(text).replace("%WORKER_NAME%", worker or "")


# Kryptex coins whose stratum was checked: ticker -> (algo, TCP port, host, miner).
# host None = <ticker>.kryptex.network; miner None = first miner supporting the algo.
# In Extra config: kryptex wallet=krxXXXX coins=RVN,ERG,...
KRYPTEX_COINS = {
    "RVN": ("kawpow", 7031, None, None),
    "ETC": ("etchash", 7033, None, None),
    "XEL": ("xelishashv3", 7019, None, None),
    "NEXA": ("nexapow", 7026, None, None),
    "ALPH": ("alephium", 7010, None, None),
    # checked from the rig (subscribe answered) on the -eu host, 2026-12-01
    "QUAI": ("kawpow", 7043, "quai-kawpow-eu", "rigel"),  # Rigel: --coin quai
    "ERG": ("autolykos2", 7021, "erg-eu", None),
    "CFX": ("octopus", 7027, "cfx-eu", None),
    "ETHW": ("ethash", 7034, "ethw-eu", None),
    # pool.kryptex.com/qtc, read from rig2 2026-12-03: "Quantus", servers qtc(-eu/-us/...).kryptex.network,
    # TCP 7049 / SSL 8049, "wallet/worker or username/worker", auto-convert; KRig needs stratum+ssl on Kryptex.
    # Same chain as WhatToMine's QUANTUS (QPoW): block heights matched within 3 blocks.
    "QUANTUS": ("quantus", 8049, "qtc-eu", "krig"),
    # Pearl: stratum+ssl://prl-eu.kryptex.network:8048 mined by KRig on rig2 since 2026-12-01
    # (prl.kryptex.network:8048 took over as backup when prl-eu went down, 2026-12-02)
    "PRL": ("pearlhash", 8048, "prl-eu", "krig"),
}
KRYPTEX_SSL_PORTS = {8048, 8049}  # shortcuts on a TLS port: stratum+ssl://
# Kryptex pool fee (%) of the default payout mode (PPS+ or PROP, not SOLO), read from rig2 on
# pool.kryptex.com/<coin> (quai-kawpow, qtc) 2026-12-04; same fee with auto-convert or your own wallet.
KRYPTEX_FEES = {"RVN": 1.0, "ETC": 1.0, "XEL": 1.0, "NEXA": 3.0, "ALPH": 2.0, "QUAI": 1.0, "ERG": 1.0,
                "CFX": 1.0, "ETHW": 1.0, "QUANTUS": 3.0, "PRL": 3.0}
# Kryptex coins paid only to your own wallet (no auto-convert, so no Kryptex account login).
# pool.kryptex.com/quai-kawpow, read from rig2 2026-12-03: "Wallet format: wallet/worker" only,
# "Auto-convert: Coming soon / No"; a krx account gets "Invalid login".
KRYPTEX_WALLET_ONLY = {"QUAI": "a QUAI wallet address (Kryptex recommends Pelagus Wallet)"}

COIN_KEYS = {"algo": "algo", "url": "url", "user": "user", "wallet": "user", "pass": "pass", "password": "pass",
             "fee": "pool_fee_pct", "pool_fee": "pool_fee_pct", "pool_fee_pct": "pool_fee_pct",
             "miner_fee": "miner_fee_pct", "minerfee": "miner_fee_pct", "miner_fee_pct": "miner_fee_pct",
             "hashrate": "hashrate", "miner": "miner", "wtm": "wtm_name", "wtm_name": "wtm_name",
             "backup": "backup_urls", "backups": "backup_urls", "backup_urls": "backup_urls",
             "args": "extra_args", "extra_args": "extra_args"}
OC_KEYS = {"core": "core_offset", "core_offset": "core_offset", "core_lock": "core_lock", "corelock": "core_lock",
           "lcore": "core_lock", "mem": "mem_offset", "mem_offset": "mem_offset", "mem_lock": "mem_lock",
           "memlock": "mem_lock", "lmem": "mem_lock", "pl": "pl", "power": "pl"}
SWITCH_KEYS = {"threshold": "threshold_pct", "threshold_pct": "threshold_pct", "confirm": "confirm_minutes",
               "confirm_minutes": "confirm_minutes", "hold": "min_hold_minutes",
               "min_hold_minutes": "min_hold_minutes", "force": "force_coin", "force_coin": "force_coin",
               "benchmark": "benchmark", "autobench": "benchmark", "power_cost": "power_cost",
               "electricity": "power_cost", "kwh": "power_cost"}
BOOL_KEYS = ("auto_update",)
# HiveOS messages that can be turned off or on (GPU errors and pool failures are always sent)
NOTIFY_KEYS = {"top": "top", "switch": "switch", "new": "new_coin", "new_coin": "new_coin",
               "new_coins": "new_coin", "bench": "bench", "benchmark": "bench", "close": "close",
               "daily": "daily"}
NOTIFY_DEFAULTS = {"top": True, "switch": True, "new_coin": True, "bench": True, "close": 0.0, "daily": None}


def parse_notify(d):
    """notify options (Extra config) -> {"top", "switch", "new_coin", "bench": bool,
    "close": percent (0 = off), "daily": (hour, minute) or None}."""
    out = dict(NOTIFY_DEFAULTS)
    for k, v in (d or {}).items():
        name = NOTIFY_KEYS.get(str(k).lower())
        if not name:
            raise HiveSwitchError("notify: unknown option %r (known: %s)" % (k, ", ".join(sorted(NOTIFY_KEYS))))
        if name == "close":
            txt = str(v).strip().rstrip("%").replace(",", ".")
            if txt.lower() in ("off", "no", "false", ""):
                out[name] = 0.0
                continue
            try:
                out[name] = float(txt)
            except ValueError:
                raise HiveSwitchError("notify_close=%r: expected a percent, e.g. notify_close=5, or off" % v)
            if not 0 <= out[name] < 100:
                raise HiveSwitchError("notify_close=%r: expected a percent between 0 and 100" % v)
        elif name == "daily":
            txt = str(v).strip().lower()
            if txt in ("off", "no", "false", ""):
                out[name] = None
                continue
            m = re.match(r"^(\d{1,2})(?:[:h](\d{2})?)?$", txt)
            if not m or int(m.group(1)) > 23 or int(m.group(2) or 0) > 59:
                raise HiveSwitchError("notify_daily=%r: expected a time of the rig's clock, e.g. notify_daily=08:00, "
                                      "or off" % v)
            out[name] = (int(m.group(1)), int(m.group(2) or 0))
        else:
            try:
                out[name] = to_bool(v)
            except ValueError:
                raise HiveSwitchError("notify_%s=%r: expected on or off" % (k, v))
    return out
# Automatic benchmarks, from the most discreet to the most precise
AUTOBENCH_MODES = {
    "off": "no automatic benchmark (--bench COIN from the shell)",
    "new": "coins with no valid measurement only (new coin, OC changed, GPUs or driver changed)",
    "on": "new coins, and coins within 50 % of the top coin measured again after 30 days",
    "full": "new coins, and every coin measured again after 7 days",
}


def autobench_mode(v):
    """'on'/'off'/True/False/'new'/'full' -> one of AUTOBENCH_MODES (None: the default, new)."""
    if v is None:
        return "new"
    if str(v).lower() in AUTOBENCH_MODES:
        return str(v).lower()
    try:
        return "on" if to_bool(v) else "off"
    except ValueError:
        raise HiveSwitchError("autobench %r: expected %s" % (v, ", ".join(AUTOBENCH_MODES)))
def to_bool(v):
    if isinstance(v, bool):
        return v
    if str(v).lower() in ("1", "on", "yes", "true", "y"):
        return True
    if str(v).lower() in ("0", "off", "no", "false", "n"):
        return False
    raise ValueError("expected on/off, got %r" % v)


def kryptex_coin(ticker):
    """A Kryptex shortcut's coin definition (algo, url and its miner, not forced)."""
    algo, port, host, miner = KRYPTEX_COINS[ticker]
    c = {"algo": algo, "url": "stratum+%s://%s.kryptex.network:%d" % ("ssl" if port in KRYPTEX_SSL_PORTS else "tcp",
                                                                      host or ticker.lower(), port),
         "pool_fee_pct": KRYPTEX_FEES.get(ticker, 0.0)}
    if miner and not (miner == "rigel" and not has_nvidia()):
        c["miner"], c["miner_auto"] = miner, "kryptex"
    return c


# option line: name -> (section, internal key)
OPTION_KEYS = {
    "unit": ("display", "unit"), "period": ("display", "period"),
    "threshold": ("switch", "threshold_pct"), "confirm": ("switch", "confirm_minutes"),
    "hold": ("switch", "min_hold_minutes"), "force": ("switch", "force_coin"),
    "autobench": ("switch", "benchmark"), "power_cost": ("switch", "power_cost"), "ban": ("switch", "ban"),
    "autotune": ("switch", "autotune"),
    "auto_update": ("auto_update", None), "verthash_dat": ("verthash_dat", None),
    "notify": ("notify", "*"), "notify_top": ("notify", "top"), "notify_switch": ("notify", "switch"),
    "notify_new": ("notify", "new_coin"), "notify_bench": ("notify", "bench"),
    "notify_close": ("notify", "close"), "notify_daily": ("notify", "daily"),
}
POOL_KEYS = {"kryptex": ("wallet", "coins", "fee"), "zpool": ("wallet", "pay", "region", "algos")}
EXTRA_SYNTAX = ("kryptex wallet=krxXXXX coins=PRL,RVN fee=1 | zpool wallet=ADDRESS pay=RVN | "
                "pool coin=FIRO algo=firopow url=stratum+tcp://HOST:PORT wallet=WALLET fee=1 | "
                "coin QUANTUS miner=forge | option unit=eur notify_daily=08:00 | oc kawpow core=100 mem=2000 pl=280")


def parse_simple_config(text):
    """Extra config in the line syntax -> the JSON form used internally.

    One setting per line (or separated by ';'), '#' starts a comment, options are key=value:
        kryptex wallet=krxABC coins=PRL,RVN,ERG fee=1      Kryptex coins on one account
        zpool wallet=RAddress pay=RVN region=eu            every zpool algo, paid in RVN
        pool coin=FIRO algo=firopow url=stratum+tcp://pool:3104 wallet=W.%WORKER_NAME% fee=1
        coin QUANTUS miner=forge fee=3                     options for one coin of a pool line
        option unit=eur notify_daily=08:00 threshold=5     general options
        oc kawpow,firopow core=100 mem=2000 pl=280         OC per algo (or per coin)
        oc pearlhash miner=forge core=150 pl=300           OC of an algo with one miner only
    A line of another form (the syntax before 1.1.0) is skipped with a warning.
    """
    out = {"coins": {}, "oc": {}, "switch": {}}
    oc_targets, coin_opts, ignored, unknown_opts = {}, [], [], []
    for raw in re.split(r"[\n;]", text):
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        if not line:
            continue
        try:
            words = shlex.split(line)
        except ValueError as e:
            raise HiveSwitchError("Extra config, '%s': %s" % (line, e))
        head, rest = words[0].lower(), words[1:]
        # "coins=PRL, RVN, NEXA": the words after a comma belong to the value before
        merged = []
        for w in rest:
            if merged and "=" not in w and (merged[-1].endswith(",") or w.startswith(",")):
                merged[-1] += w
            else:
                merged.append(w)
        kv = {}
        pos = []
        for w in merged:
            if "=" in w and "://" not in w.split("=", 1)[0]:
                k, v = w.split("=", 1)
                kv[k.lower()] = v
            else:
                pos.append(w)

        def fail(what):
            raise HiveSwitchError("Extra config, '%s': %s" % (line, what))

        def coin_fields(d, allowed):
            c, oc = {}, {}
            for k, v in d.items():
                if k in OC_KEYS:
                    oc[OC_KEYS[k]] = v.replace(",", " ")
                elif k in COIN_KEYS and COIN_KEYS[k] in allowed:
                    c[COIN_KEYS[k]] = v
                else:
                    fail("unknown option %r (known: %s)" % (k, ", ".join(sorted(
                        [x for x in COIN_KEYS if COIN_KEYS[x] in allowed] + list(OC_KEYS)))))
            if oc:
                c["oc"] = oc
            if "backup_urls" in c:
                c["backup_urls"] = [u for u in re.split(r"[,\s]+", c["backup_urls"]) if u and u.lower() not in ("none", "off")]
            if "extra_args" in c:
                c["extra_args"] = shlex.split(c["extra_args"])
            return c

        def add_coin(ticker, c):
            if ticker in out["coins"]:
                fail("%s is already on another pool line" % ticker)
            out["coins"][ticker] = c

        if head == "kryptex":
            if pos or not kv.get("wallet") or not kv.get("coins"):
                fail("write 'kryptex wallet=krxXXXX coins=PRL,RVN,ERG [fee=N to replace Kryptex's own fees]'")
            bad = [k for k in kv if k not in POOL_KEYS["kryptex"]]
            if bad:
                fail("unknown kryptex option %r (known: wallet, coins, fee; per coin: a 'coin' line)" % bad[0])
            for ticker in [t.upper() for t in re.split(r"[,\s]+", kv["coins"]) if t]:
                if ticker not in KRYPTEX_COINS:
                    fail("%s is not a Kryptex shortcut (known: %s); use a 'pool' line for it"
                         % (ticker, ", ".join(sorted(KRYPTEX_COINS))))
                c = kryptex_coin(ticker)
                c["user"] = kv["wallet"]
                if not kv["wallet"].lower().startswith("krx") and not re.search(r"[/.]", kv["wallet"]):
                    c["user"] += "/%WORKER_NAME%"  # own wallet (QUAI): Kryptex format wallet/worker
                if "fee" in kv:
                    c["pool_fee_pct"] = kv["fee"]
                add_coin(ticker, c)
        elif head == "zpool":
            if pos or not kv.get("wallet") or not kv.get("pay"):
                fail("write 'zpool wallet=YOUR_ADDRESS pay=RVN [region=eu] [algos=kawpow,firopow]'")
            bad = [k for k in kv if k not in POOL_KEYS["zpool"]]
            if bad:
                fail("unknown zpool option %r (known: wallet, pay, region, algos)" % bad[0])
            zp = {"address": kv["wallet"], "currency": kv["pay"].upper()}
            if kv.get("region"):
                zp["region"] = kv["region"].lower()
            if kv.get("algos"):
                zp["algos"] = [a for a in re.split(r"[,\s]+", kv["algos"].lower()) if a]
            out["zpool"] = zp
        elif head == "pool":
            ticker = kv.pop("coin", "").upper()
            if pos or not re.match(r"^[A-Z0-9_-]+$", ticker) or not kv.get("algo") or not kv.get("url") \
                    or not (kv.get("wallet") or kv.get("user")):
                fail("write 'pool coin=FIRO algo=firopow url=stratum+tcp://HOST:PORT wallet=WALLET [fee=1]'")
            c = coin_fields(kv, set(COIN_KEYS.values()))
            c["algo"] = c["algo"].lower()
            add_coin(ticker, c)
        elif head == "coin":
            if len(pos) != 1 or not kv:
                fail("write 'coin TICKER key=value ...', e.g. 'coin QUANTUS miner=forge'")
            allowed = set(COIN_KEYS.values()) - {"algo", "url", "user", "pass"}
            coin_opts.append((pos[0].upper(), coin_fields(kv, allowed), line))
        elif head == "option":
            if pos or not kv:
                fail("write 'option key=value ...' (known: %s)" % ", ".join(OPTION_KEYS))
            for k, v in kv.items():
                if k not in OPTION_KEYS:  # maybe an option of a newer version: the rig keeps mining
                    unknown_opts.append("%s=%s" % (k, v))
                    continue
                section, name = OPTION_KEYS[k]
                if section == "auto_update":
                    try:
                        sec = update_interval(v)
                    except HiveSwitchError as e:
                        fail(str(e))
                    out["auto_update"] = v if sec not in (0, UPDATE_CHECK_SEC) else sec > 0
                elif section == "verthash_dat":
                    out["verthash_dat"] = v
                elif section == "display":
                    out.setdefault("display", {})[name] = v
                    Units(**out["display"])  # validates the value
                elif section == "switch":
                    if name == "autotune" and v.lower() not in ("off", "on", "perf", "eco"):
                        fail("autotune=%r: off or on (perf or eco to force the goal)" % v)
                    out["switch"][name] = autobench_mode(v) if name == "benchmark" else v
                elif name == "*":  # notify=off / on: the optional messages
                    if v.lower() not in ("on", "off"):
                        fail("notify=%r: on or off (one message: notify_top, notify_switch, notify_new, "
                             "notify_bench, notify_close=5, notify_daily=08:00)" % v)
                    out.setdefault("notify", {}).update({x: v.lower() for x in ("top", "switch", "new_coin", "bench")})
                else:
                    out.setdefault("notify", {})[name] = v
            if "notify" in out:
                parse_notify(out["notify"])  # validates the values
        elif head == "oc":
            if len(pos) != 1:
                fail("write 'oc ALGO core=.. mem=.. pl=..' (several algos: oc etchash,ethash ...)")
            miner = kv.pop("miner", "").lower()
            if miner and miner not in MINERS:
                fail("oc ... miner=%s: unknown miner (known: %s)" % (miner, ", ".join(sorted(MINERS))))
            bad = [k for k in kv if k not in OC_KEYS]
            if bad:
                fail("unknown oc option %r (known: %s)" % (bad[0], ", ".join(sorted(OC_KEYS))))
            oc = {OC_KEYS[k]: v.replace(",", " ") for k, v in kv.items()}
            for target in [t for t in pos[0].split(",") if t]:
                if miner:  # this algo's OC with that miner only: 'oc pearlhash miner=forge ...'
                    if target.lower() not in MINERS[miner]["algos"]:
                        fail("oc %s miner=%s: %s does not mine %s (its algos: %s)" % (
                            target, miner, miner, target, ", ".join(MINERS[miner]["algos"])))
                    target = oc_key(target.lower(), miner)
                oc_targets[target] = oc
        else:
            ignored.append(line)
    for ticker, c, line in coin_opts:
        if ticker not in out["coins"]:
            raise HiveSwitchError("Extra config, '%s': %s is on no pool line (kryptex coins=..., or a "
                                  "'pool coin=%s ...' line)" % (line, ticker, ticker))
        oc = c.pop("oc", None)
        out["coins"][ticker].update(c)
        if oc:
            out["coins"][ticker].setdefault("oc", {}).update(oc)
    algos = {a for m in MINERS.values() for a in m["algos"]}
    for target, oc in oc_targets.items():
        if "@" not in target and target.lower() not in algos and target.upper() in out["coins"]:  # "oc quantus": the algo
            out["coins"][target.upper()]["oc"] = oc
        else:
            out["oc"][target.lower()] = oc
    if out["coins"] or out.get("zpool"):
        out["pools"] = True
    for line in ignored:
        log.warning("Extra config, '%s': not a setting of this version, skipped. Lines start with kryptex, "
                    "zpool, pool, coin, option or oc: %s", line, EXTRA_SYNTAX)
    if ignored:
        hive_message("warning", "hiveswitch: Extra config, %d line(s) of an older syntax skipped ('%s'). "
                     "See the README, Extra config" % (len(ignored), ignored[0]))
        out["ignored"] = ignored
    if unknown_opts:
        log.warning("Extra config: option %s unknown to hiveswitch %s, skipped (an option of a newer version? "
                    "known: %s)", ", ".join(unknown_opts), VERSION, ", ".join(OPTION_KEYS))
        hive_message("warning", "hiveswitch %s: Extra config, option %s unknown, skipped"
                     % (VERSION, ", ".join(unknown_opts)))
        out["unknown_options"] = unknown_opts
    return out


def parse_extra(text):
    """Extra config arguments: JSON object, or the simple line syntax."""
    text = (text or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            return json.loads(text)
        except ValueError as e:
            raise HiveSwitchError("Extra config is not valid JSON: %s" % e)
    return parse_simple_config(text)


# --------------------------------------------------------------------------- #
# zpool.ca: multi-algo pool, one payout address (BTC, LTC, RVN, ...) for every algo
# --------------------------------------------------------------------------- #
# https://www.zpool.ca : stratum+tcp://<algo>.<region>.mine.zpool.ca:<port>,
# username = payout address, password c=<payout currency>. /api/status gives per algo the
# port, the pool fee and the estimated BTC/day per mbtc_mh_factor MH/s.

ZPOOL_STATUS_URL = "https://www.zpool.ca/api/status"
ZPOOL_ALGOS = {  # zpool algo -> our algo name (miner support)
    "kawpow": "kawpow", "evrprogpow": "evrprogpow", "firopow": "firopow", "meowpow": "meowpow",
    "phihash": "phihash", "verthash": "verthash", "sha512256d": "sha512256d", "heavyhash": "heavyhash",
}


def pick_miner(algo, url=None):
    """First miner of MINERS for an algo. A miner free only on Kryptex (KRig) is skipped for
    another pool (url given and not Kryptex)."""
    return next((name for name, m in MINERS.items() if algo in m["algos"]
                 and not (m.get("nvidia_only") and not has_nvidia())
                 and not m.get("opt_in")
                 and not (m.get("kryptex_only") and url is not None and not is_kryptex(url))), None)


def legacy_miner(c):
    """The miner a coin had before 1.0.5, for a measurement saved without one: then the first
    miner of MINERS was chosen whatever the pool, and KRig mined Pearl only."""
    if not c.get("miner_auto") or (c["miner_auto"] == "kryptex" and c.get("miner") != "krig"):
        return c.get("miner")  # forced, or a Kryptex shortcut's miner (KRig in that table since 1.0.5)
    algo = (c.get("algo") or "").lower()
    return "krig" if algo == "pearlhash" else pick_miner(algo, "")


def zpool_coins(zp, status, worker):
    """Coin definitions for every zpool algo we can mine. zp: {"address", "currency", "region", "algos"}."""
    coins = {}
    wanted = [a.lower() for a in zp.get("algos") or []]
    for zalgo, algo in ZPOOL_ALGOS.items():
        st = status.get(zalgo)
        miner = pick_miner(algo, "")  # zpool: not a Kryptex pool
        if not st or not miner or (wanted and zalgo not in wanted):
            continue
        url = "stratum+tcp://%s.%s.mine.zpool.ca:%d" % (zalgo, zp.get("region") or "eu", int(st["port"]))
        key = "ZP-" + zalgo.upper()
        coins[key] = {"key": key, "algo": algo, "miner": miner, "url": url, "urls": [url],
                      "user": zp["address"], "pass": "c=%s,ID=%s" % (zp.get("currency") or "BTC", worker or "rig"),
                      "hashrate_hs": None, "pool_fee_pct": 0.0, "source": "zpool", "zpool_algo": zalgo}
    return coins


def zpool_revenue(st, hashrate):
    """BTC/day for a hashrate (H/s) from a zpool /api/status entry, after the pool fee."""
    try:
        est = float(st.get("estimate_last24h") or st.get("estimate_current") or 0)
        factor = float(st.get("mbtc_mh_factor") or 1)
        fee = float(st.get("fees") or 0)
    except (TypeError, ValueError):
        return None
    return est * (hashrate / 1e6) / factor * (1.0 - fee / 100.0)


def has_nvidia():
    return shutil.which("nvidia-smi") is not None


def is_kryptex(url):
    if not (url or "").strip():
        return False
    host = split_pool_url(url)[0].split(":")[0].lower()
    return host.endswith(".kryptex.network")


def build_coins(cfg, worker):
    """Coin definitions from the Extra config, else from the flight sheet.

    When the Extra config has pool lines (kryptex, zpool, pool), its coins are the coins
    and the flight sheet's pool and wallet are not used. Otherwise the flight sheet's coin is
    mined (and an Extra config in JSON may add coins without url/user that take them from it).
    """
    extra = cfg.get("extra") or {}
    if extra.get("pools"):  # line syntax with kryptex/zpool/pool lines: the flight sheet's pool is not used
        cfg = dict(cfg, flight_sheet={}, meta_coin=None, extra_only=True)
    fs = cfg.get("flight_sheet") or {}
    # several pools selected in the flight sheet: HiveOS puts one URL per line in CUSTOM_URL
    # (seen on rig2, 2026-12-04); the first is the pool, the others its backups
    fs_urls = [u for u in re.split(r"[\s,]+", fs.get("url") or "") if u]
    fs = dict(fs, url=fs_urls[0] if fs_urls else fs.get("url"))
    fs_key = (cfg.get("meta_coin") or "").upper() or "COIN"
    fs_algo = (fs.get("algo") or "").lower()
    fs_coin = {"url": fs.get("url"), "user": fs.get("user"), "pass": fs.get("pass"), "algo": fs.get("algo"),
               "backup_urls": fs_urls[1:] or None}
    coins = {}
    inherited = False
    fs_krx = is_kryptex(fs.get("url")) or str(fs.get("user") or "").lower().startswith("krx")
    for key, c in (extra.get("coins") or {}).items():
        key, c = key.upper(), dict(c)
        if key != fs_key and key in KRYPTEX_COINS and not c.get("url"):
            algo, port, host, miner = KRYPTEX_COINS[key]
            c.setdefault("algo", algo)
            if miner and not (miner == "rigel" and not has_nvidia()) and not c.get("miner"):
                c["miner"], c["miner_auto"] = miner, "kryptex"  # the shortcut's miner, not forced
            c["url"] = "stratum+%s://%s.kryptex.network:%d" % ("ssl" if port in KRYPTEX_SSL_PORTS else "tcp",
                                                               host or key.lower(), port)
            c.setdefault("pool_fee_pct", KRYPTEX_FEES.get(key, 0.0))
        if key != fs_key and fs_key != "COIN" and not c.get("url") and not c.get("algo"):
            # a ticker alone that is neither the flight sheet coin nor a Kryptex shortcut: it would
            # take the flight sheet's pool and mine that coin under another name
            log.warning("Extra config: %s skipped, no pool for it (Kryptex shortcuts: %s). Write "
                        "'pool coin=%s algo=ALGO url=stratum+tcp://POOL:PORT wallet=WALLET'", key,
                        ", ".join(sorted(KRYPTEX_COINS)), key)
            continue
        if key != fs_key and not c.get("user") and fs_krx and is_kryptex(c.get("url")):
            c["user"], c["pass"] = fs.get("user"), c.get("pass") or fs.get("pass")  # same Kryptex account
        if (key in KRYPTEX_WALLET_ONLY and is_kryptex(c.get("url"))
                and str(c.get("user") or "").lower().startswith("krx")):
            log.warning("Extra config: %s skipped, Kryptex pays %s only to your own wallet, not to a Kryptex "
                        "account (krx...: \"Invalid login\"). Write 'kryptex wallet=YOUR_%s_ADDRESS coins=%s', "
                        "with %s", key, key, key, key, KRYPTEX_WALLET_ONLY[key])
            continue
        algo = (c.get("algo") or "").lower()
        if key == fs_key or ((not c.get("url") or not c.get("user")) and algo in ("", fs_algo)):
            for field, value in fs_coin.items():
                if not c.get(field) and value:
                    c[field] = value
            inherited = True
        coins[key] = c
    if not inherited and fs_key not in coins:
        same = [k for k, c in coins.items()
                if substitute(c.get("url") or "", worker) == substitute(fs_coin["url"] or "", worker)
                and substitute(c.get("user") or "", worker) == substitute(fs_coin["user"] or "", worker)]
        if not same and (fs_coin["url"] or not (coins or cfg.get("extra_only"))):
            coins[fs_key] = fs_coin
    skipped = []
    for key, c in list(coins.items()):
        algo = (c.get("algo") or "").lower()
        if not c.get("miner"):
            c["miner"] = pick_miner(algo, c.get("url") or "")
            c["miner_auto"] = True
        if c["miner"] not in MINERS:
            # skipped, not fatal: a config written for a newer version must not stop all mining
            why = "coin %s: unknown or missing miner %r (known: %s)" % (key, c.get("miner"), ", ".join(sorted(MINERS)))
            if c.get("miner"):
                why += "; this hiveswitch version may be older than the config"
            skipped.append(why)
            del coins[key]
            continue
        for field in ("url", "user"):
            if not c.get(field):
                raise HiveSwitchError("coin %s: missing %r" % (key, field))
            c[field] = substitute(c[field], worker)
        # Kryptex: account "krxXXXX" alone -> "krxXXXX/<worker>", so the pool shows the rig name
        if (worker and is_kryptex(c["url"]) and c["user"].lower().startswith("krx")
                and "/" not in c["user"] and "." not in c["user"]):
            c["user"] = "%s/%s" % (c["user"], worker)
        backups = c.get("backup_urls")
        if backups is None:
            backups = kryptex_backups(c["url"])
        if isinstance(backups, str):
            backups = [backups]
        c["urls"] = [c["url"]] + [substitute(u, worker) for u in backups if u and u != c["url"]]
        c["hashrate_hs"] = parse_hashrate(c["hashrate"]) if c.get("hashrate") else None
        c["pool_fee_pct"] = float(c.get("pool_fee_pct", 0))
        if c.get("miner_fee_pct") is not None:
            c["miner_fee_pct"] = float(c["miner_fee_pct"])
        c["key"] = key
    if skipped and not coins:
        raise HiveSwitchError(skipped[0])
    for why in skipped:
        log.warning("Extra config: %s, skipped", why)
        hive_message("warning", "hiveswitch: %s, skipped" % why)
    return coins


def safe_members(tar, dest):
    dest = os.path.realpath(dest)
    for m in tar.getmembers():
        target = os.path.realpath(os.path.join(dest, m.name))
        if not (target == dest or target.startswith(dest + os.sep)) or m.issym() and os.path.isabs(m.linkname):
            raise HiveSwitchError("unsafe path in archive: %s" % m.name)
        yield m


# --------------------------------------------------------------------------- #
# IO helpers
# --------------------------------------------------------------------------- #

def http_get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def read_worker_name():
    try:
        with open(RIG_CONF) as f:
            for line in f:
                m = re.match(r'^\s*WORKER_NAME\s*=\s*"?([^"\n]*)"?', line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return os.environ.get("WORKER_NAME") or socket.gethostname()


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def hive_message(level, text):
    exe = shutil.which("message")
    if exe:
        try:
            subprocess.run([exe, level, text], timeout=30, check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass


def load_config(path):
    """Config written by h-config.sh from the flight sheet fields."""
    raw = load_json(path, None)
    if raw is None:
        raise HiveSwitchError("cannot read config %s" % path)
    cfg = {"flight_sheet": raw.get("flight_sheet") or {}, "extra": {}, "meta_coin": None}
    cfg["extra"] = parse_extra(raw.get("extra"))
    meta = (raw.get("meta") or "").strip()
    if meta:
        try:
            cfg["meta_coin"] = (json.loads(meta).get("custom") or {}).get("coin")
        except (ValueError, AttributeError):
            pass
    return cfg


# --------------------------------------------------------------------------- #
# Miner installation and child process
# --------------------------------------------------------------------------- #

def download_file(url, path, sha256=None):
    """Download url to path (atomically). Checks sha256 if given. Returns the sha256."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    h = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=120) as resp, open(path + ".part", "wb") as out:
        while True:
            chunk = resp.read(1 << 16)
            if not chunk:
                break
            h.update(chunk)
            out.write(chunk)
    digest = h.hexdigest()
    if sha256 and digest != sha256:
        os.remove(path + ".part")
        raise HiveSwitchError("%s: sha256 mismatch (got %s, expected %s)" % (os.path.basename(path), digest, sha256))
    os.replace(path + ".part", path)
    return digest


# --------------------------------------------------------------------------- #
# Self-update from GitHub releases
# --------------------------------------------------------------------------- #

UPDATE_REPO = "Niko-F/hiveswitch"
UPDATE_CHECK_SEC = 24 * 3600     # default: once a day (and at every start)
UPDATE_CHECK_MIN_SEC = 3600      # auto_update=1h at most often (GitHub API: 60 requests/h per IP)


def update_interval(v):
    """auto_update value (Extra config) -> seconds between update checks, 0 = off.
    on / off, or an interval: 6h, 12h, 2d (at least 1h)."""
    if v is None:
        return UPDATE_CHECK_SEC
    try:
        return UPDATE_CHECK_SEC if to_bool(v) else 0
    except ValueError:
        pass
    m = re.match(r"^\s*(\d+(?:[.,]\d+)?)\s*([hd])\s*$", str(v).lower())
    if not m:
        raise HiveSwitchError("auto_update=%r: on, off, or an interval such as 6h or 2d" % (v,))
    sec = float(m.group(1).replace(",", ".")) * (3600 if m.group(2) == "h" else 86400)
    if sec < UPDATE_CHECK_MIN_SEC:
        raise HiveSwitchError("auto_update=%r: at least 1h" % (v,))
    return sec


def fmt_interval(sec):
    return "daily" if sec == UPDATE_CHECK_SEC else "every %g %s" % (
        (sec / 86400, "days") if sec % 86400 == 0 else (sec / 3600, "h"))


def parse_version(text):
    return tuple(int(x) for x in re.findall(r"\d+", str(text))[:3])


def find_update(release, current=VERSION):
    """From a GitHub 'latest release' JSON: (version, url, sha256 or None) if newer, else None."""
    ver = str(release.get("tag_name") or "").lstrip("vV")
    if not ver or parse_version(ver) <= parse_version(current):
        return None
    for a in release.get("assets") or []:
        if a.get("name") == "hiveswitch-%s.tar.gz" % ver:
            digest = str(a.get("digest") or "")
            return ver, a.get("browser_download_url"), digest[7:] if digest.startswith("sha256:") else None
    return None


def install_update(archive, package_dir):
    """Unpack a hiveswitch release archive over package_dir (keeps config.json)."""
    tmp = os.path.join(DATA_DIR, "updates", "unpacked")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(tmp, members=safe_members(tar, tmp))
    src = os.path.join(tmp, "hiveswitch")
    for required in ("hiveswitch.py", "h-manifest.conf", "h-run.sh", "h-stats.sh", "h-config.sh"):
        if not os.path.isfile(os.path.join(src, required)):
            raise HiveSwitchError("update archive is missing hiveswitch/%s" % required)
    for name in os.listdir(src):
        if name == "config.json" or not os.path.isfile(os.path.join(src, name)):
            continue
        shutil.copy2(os.path.join(src, name), os.path.join(package_dir, name))
        os.chmod(os.path.join(package_dir, name), 0o755)
    shutil.rmtree(tmp, ignore_errors=True)


def prune_updates(keep):
    """Delete the update archives of older versions, keep the one just installed."""
    folder = os.path.dirname(keep)
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        if (name.startswith("hiveswitch-") and name.endswith((".tar.gz", ".tar.gz.part"))
                and path != keep and os.path.isfile(path)):
            try:
                os.remove(path)
            except OSError as e:
                log.warning("cannot delete old update archive %s: %s", name, e)


def self_update(state, state_path, now):
    """Install the latest GitHub release if it is newer. Returns True if installed (restart needed)."""
    try:
        rel = http_get_json("https://api.github.com/repos/%s/releases/latest" % UPDATE_REPO)
        upd = find_update(rel)
        if not upd:
            return False
        ver, url, sha = upd
        tried = state.get("update_attempt") or {}
        if tried.get("version") == ver and now - tried.get("t", 0) < 6 * 3600:
            return False  # failed recently, do not loop
        state["update_attempt"] = {"version": ver, "t": now}
        save_json(state_path, state)
        log.info("updating hiveswitch %s -> %s from %s", VERSION, ver, url)
        archive = os.path.join(DATA_DIR, "updates", "hiveswitch-%s.tar.gz" % ver)
        digest = download_file(url, archive, sha)
        if sha:
            log.info("update archive sha256 OK (%s, as published on GitHub)", digest)
        else:
            log.warning("update archive sha256 %s: no checksum published on GitHub, not verified", digest)
        install_update(archive, HERE)
        prune_updates(archive)
        hive_message("info", "hiveswitch: updated %s -> %s" % (VERSION, ver))
        return True
    except Exception as e:
        log.warning("update check failed: %s", e)
        return False


def auto_update_disabled(config_path):
    """Best effort, for a config this version cannot read: is auto_update switched off in it?"""
    try:
        with open(config_path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return False
    return re.search(r"auto_?update\W{0,6}(off|false|no|0)\b", text, re.I) is not None


def restart_self():
    log.info("restarting on the new version")
    sys.stdout.flush()
    os.execv(sys.executable, [sys.executable, "-u", os.path.abspath(__file__)] + sys.argv[1:])


def ensure_miner(name):
    """Download and unpack a miner if needed. Returns the binary path."""
    m = MINERS[name]
    dest = os.path.join(DATA_DIR, "miners", "%s-%s" % (name, m["version"]))
    binary = find_file(dest, m["binary"])
    if binary:
        return binary
    url = m["url"].format(version=m["version"], version_dash=m["version"].replace(".", "-"))
    archive = os.path.join(DATA_DIR, "downloads", os.path.basename(url))
    log.info("downloading %s %s from %s", name, m["version"], url)
    digest = download_file(url, archive, m["sha256"])
    if not m["sha256"]:
        log.warning("%s: sha256 not pinned, downloaded archive sha256=%s", name, digest)
    else:
        log.info("%s archive sha256 OK (%s)", name, digest)
    tmp = dest + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(tmp, members=safe_members(tar, tmp))
    shutil.rmtree(dest, ignore_errors=True)
    os.replace(tmp, dest)
    binary = find_file(dest, m["binary"])
    if not binary:
        raise HiveSwitchError("%s: binary %s not found in archive" % (name, m["binary"]))
    os.chmod(binary, 0o755)
    return binary


def find_file(root, name):
    for dirpath, _, files in os.walk(root):
        if name in files:
            return os.path.join(dirpath, name)
    return None


def _child_preexec():
    os.setsid()
    try:  # kill the child if we die (Linux only)
        import ctypes
        ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:
        pass


ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[()][0-9A-Za-z]|[@-Z\\-_])")


def strip_ansi(text):
    """Terminal escape sequences out of a miner's output line."""
    return ANSI_RE.sub("", text)


def copy_output(src, dst, tail=None):
    """Copy a child's output to ours without escape codes, line by line, until it closes.
    tail: a deque that keeps the last lines (to tell why a miner failed)."""
    try:
        for raw in iter(src.readline, b""):
            line = strip_ansi(raw.decode("utf-8", "replace")).replace("\r", "")
            if line.strip():
                dst.write(line if line.endswith("\n") else line + "\n")
                dst.flush()
                if tail is not None:
                    tail.append(line.strip())
    except (OSError, ValueError):
        pass


# A miner's output line that says why it does not hash. Seen on rig2 (SRBMiner 3.9.2, FiroPoW on
# RTX 3080 10 GB, 2026-12-04): "GPU0 not enough memory for epoch 1207 [firopow]".
MINER_ERROR_RE = re.compile(r"not enough (?:gpu |video )?memory|out of memory|insufficient memory|error|fail|"
                            r"cannot|can't|unable|invalid|unknown|unsupported|not supported|refused|denied|"
                            r"unauthori[sz]ed|dead\b", re.I)
MINER_NO_ERROR_RE = re.compile(r"\b0 (?:errors?|fail\w*)\b|\b(?:errors?|fail\w*|invalid)\s*[:=]?\s*0\b", re.I)  # counters at 0
# Errors a retry does not fix while the GPUs stay the same (a GPU change clears the failures)
MINER_ERROR_PERMANENT_RE = re.compile(r"not enough (?:gpu |video )?memory|out of memory|insufficient memory", re.I)


def miner_error(lines):
    """The miner's line that best says why it failed: the last memory error, else the last error
    line, or None. lines: its last output lines, oldest first."""
    lines = list(lines or [])
    for pattern in (MINER_ERROR_PERMANENT_RE, MINER_ERROR_RE):
        found = [line for line in lines if pattern.search(line) and not MINER_NO_ERROR_RE.search(line)]
        if found:
            return found[-1][:200]
    return None


STATS_PATHS = {"hiveos": "/hiveos", "srbminer": "/", "rigel": "/", "lolminer": "/", "forge": "/summary"}


class Child(object):
    """A running miner process."""

    def __init__(self, coin, binary, port):
        self.coin = coin
        self.adapter = MINERS[coin["miner"]]
        self.port = port
        cmd = [binary] + self.adapter["args"](coin, port)
        env = dict(os.environ)
        lib = os.path.join(os.path.dirname(binary), self.adapter.get("lib_dir") or "")
        if self.adapter.get("lib_dir") and os.path.isdir(lib):
            env["LD_LIBRARY_PATH"] = lib + os.pathsep + env.get("LD_LIBRARY_PATH", "")
        if self.adapter.get("env"):
            env.update(self.adapter["env"](binary))
        log.info("starting %s for %s: %s", coin["miner"], coin["key"], " ".join(redact(cmd)))
        kwargs = {"preexec_fn": _child_preexec} if os.name == "posix" else {}
        # its output goes through us: escape codes removed, last lines kept to tell why it failed
        self.tail = collections.deque(maxlen=100)
        self.proc = subprocess.Popen(cmd, cwd=os.path.dirname(binary), env=env, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, **kwargs)
        threading.Thread(target=copy_output, args=(self.proc.stdout, sys.stdout, self.tail), daemon=True).start()
        self.started = time.time()

    def alive(self):
        return self.proc.poll() is None

    def error_line(self):
        """The miner's last output line that says what went wrong, or None."""
        return miner_error(self.tail)

    def stop(self, timeout=15):
        if not self.alive():
            return
        log.info("stopping %s (pid %d)", self.coin["miner"], self.proc.pid)
        try:
            if os.name == "posix":
                os.killpg(self.proc.pid, signal.SIGTERM)
            else:
                self.proc.terminate()
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            # never raise: a miner stuck on a hung GPU (Xid 119/154 on rig2) ignored SIGTERM and
            # the second wait killed the whole daemon
            log.warning("%s (pid %d) did not stop in %d s: SIGKILL", self.coin["miner"], self.proc.pid, timeout)
            try:
                if os.name == "posix":
                    os.killpg(self.proc.pid, signal.SIGKILL)
                else:
                    self.proc.kill()
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                log.error("%s (pid %d) still alive after SIGKILL (stuck in the driver?), left behind",
                          self.coin["miner"], self.proc.pid)
            except OSError:
                pass
        except OSError:  # ProcessLookupError: already gone
            pass

    def raw_stats(self):
        """The miner's own API answer (for diagnostics), or None."""
        path = STATS_PATHS.get(self.adapter["stats"])
        try:
            return http_get_json("http://127.0.0.1:%d%s" % (self.port, path), timeout=3) if path else None
        except Exception:
            return None

    def gpu_shares(self):
        """Per-GPU share counters (see gpu_shares()), or None for a miner without them."""
        kind = {"hiveos": "krig"}.get(self.adapter["stats"], self.adapter["stats"])
        if kind not in ("krig", "srbminer", "rigel"):
            return None
        try:
            return gpu_shares(kind, http_get_json("http://127.0.0.1:%d/" % self.port, timeout=3))
        except Exception:
            return None

    def stats(self):
        """HiveOS stats of the child: (khs, stats_dict) or (0, None)."""
        if self.adapter["stats"] == "hiveos":
            try:
                d = http_get_json("http://127.0.0.1:%d/hiveos" % self.port, timeout=3)
                return float(d.get("khs") or 0), d.get("stats")
            except Exception:
                return 0.0, None
        parser = {"srbminer": parse_srb_stats, "rigel": parse_rigel_stats,
                  "lolminer": parse_lolminer_stats, "forge": parse_forge_stats}.get(self.adapter["stats"])
        if parser:
            try:
                return parser(http_get_json("http://127.0.0.1:%d%s" % (self.port, STATS_PATHS[self.adapter["stats"]]),
                                            timeout=3))
            except Exception:
                return 0.0, None
        return 0.0, None


_GPU_CACHE = {"t": 0, "data": {}}


def gpu_sensors():
    """{pci_bus_decimal: (temp, fan)} from nvidia-smi, cached 10 s. Empty if unavailable."""
    if time.time() - _GPU_CACHE["t"] < 10:
        return _GPU_CACHE["data"]
    data = {}
    exe = shutil.which("nvidia-smi")
    if exe:
        try:
            out = subprocess.run([exe, "--query-gpu=pci.bus,temperature.gpu,fan.speed",
                                  "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10).stdout
            for line in out.splitlines():
                parts = [x.strip() for x in line.split(",")]
                if len(parts) == 3:
                    to_int = lambda v: int(float(v)) if re.match(r"^[0-9.]+$", v) else 0
                    data[int(parts[0], 16)] = (to_int(parts[1]), to_int(parts[2]))
        except Exception:
            pass
    _GPU_CACHE.update(t=time.time(), data=data)
    return data


# --------------------------------------------------------------------------- #
# Overclocking per algorithm (NVIDIA, through HiveOS nvtool)
# --------------------------------------------------------------------------- #
# HiveOS applies the OC of the flight sheet's algo only. When hiveswitch mines
# another algo, it applies the OC given in Extra config ("oc": {"kawpow": {...}})
# and puts the HiveOS OC (/hive-config/nvidia-oc.conf) back afterwards.

NVIDIA_OC_CONF = "/hive-config/nvidia-oc.conf"
OC_FIELDS = (  # Extra config name, HiveOS nvidia-oc.conf name, nvtool option
    ("core_offset", "CLOCK", "--setcoreoffset"),
    ("core_lock", "LCLOCK", "--setcore"),
    ("mem_offset", "MEM", "--setmemoffset"),
    ("mem_lock", "LMEM", "--setmem"),
    ("pl", "PLIMIT", "--setpl"),
)


def parse_hive_oc(text):
    """nvidia-oc.conf text -> OC dict with the Extra config names."""
    conf = {}
    for line in text.splitlines():
        m = re.match(r'^\s*([A-Z_]+)=\"?([^"]*)\"?\s*$', line)
        if m:
            conf[m.group(1)] = m.group(2).strip()
    return {name: conf.get(hive, "") for name, hive, _ in OC_FIELDS}


MIN_FIXCLOCK = 500  # HiveOS: core values from 500 up are locked clocks


def normalize_oc(oc):
    """OC dict -> {field: "v" or "v1 v2 ..."} for every field, missing = "0". Like HiveOS
    (/hive/sbin/nvidia-oc, MIN_FIXCLOCK=500), a core value of 500 or more is a locked clock,
    not an offset, so HiveOS templates can be copied as they are."""
    vals = {}
    for name, _, _ in OC_FIELDS:
        v = str(oc.get(name) if oc.get(name) not in (None, "") else 0).replace(",", " ").split() or ["0"]
        for x in v:
            if not re.match(r"^-?\d+$", x):
                raise HiveSwitchError("oc %s: %r is not a whole number" % (name, x))
        vals[name] = v
    n = max(len(v) for v in vals.values())
    offs = [vals["core_offset"][min(i, len(vals["core_offset"]) - 1)] for i in range(n)]
    if any(int(x) >= MIN_FIXCLOCK for x in offs):
        locks = [vals["core_lock"][min(i, len(vals["core_lock"]) - 1)] for i in range(n)]
        vals["core_lock"] = [o if int(o) >= MIN_FIXCLOCK else l for o, l in zip(offs, locks)]
        vals["core_offset"] = ["0" if int(o) >= MIN_FIXCLOCK else o for o in offs]
    out = {}
    for name, v in vals.items():
        out[name] = v[0] if len(set(v)) == 1 else " ".join(v)
    return out


def oc_commands(oc, gpu_count):
    """nvtool argument lists for an OC dict. Missing/empty fields go back to the driver default (0).
    A field can be one value for all GPUs or one value per GPU separated by spaces, like in HiveOS."""
    norm = normalize_oc(oc)
    per_gpu = {opt: norm[name].split() for name, _, opt in OC_FIELDS}
    if all(len(v) == 1 for v in per_gpu.values()):
        cmd = []
        for _, _, opt in OC_FIELDS:
            cmd += [opt, per_gpu[opt][0]]
        return [cmd]
    cmds = []
    for i in range(gpu_count):
        cmd = ["-i", str(i)]
        for _, _, opt in OC_FIELDS:
            vals = per_gpu[opt]
            cmd += [opt, vals[i] if i < len(vals) else vals[-1]]
        cmds.append(cmd)
    return cmds


def oc_label(oc):
    norm = normalize_oc(oc)  # shows "core_lock 1100" for "core=1100", as applied
    return ", ".join("%s %s" % (name, v) for name, v in norm.items() if v != "0")


def parse_gpu_count(text):
    """GPU count from `nvtool --gpucount`. nvtool 1.8.8 prints 'HiveOS NVtool 1.8.8', 'GPU count: 4'
    then one 'DEVICE #n:' line per GPU; a bare number is accepted too. 0 if not found."""
    m = re.search(r"GPU count:\s*(\d+)", text or "")
    if m:
        return int(m.group(1))
    words = (text or "").split()
    return int(words[0]) if len(words) == 1 and words[0].isdigit() else 0


def gpu_count(nvtool):
    """Number of NVIDIA GPUs: nvtool --gpucount, else the 'GPU n:' lines of nvidia-smi -L. 0 if unknown."""
    try:
        n = parse_gpu_count(subprocess.run([nvtool, "--gpucount"], capture_output=True, text=True,
                                           timeout=20).stdout)
        if n:
            return n
    except Exception:
        pass
    smi = shutil.which("nvidia-smi")
    try:
        out = subprocess.run([smi, "-L"], capture_output=True, text=True, timeout=20).stdout if smi else ""
    except Exception:
        out = ""
    return len([line for line in out.splitlines() if re.match(r"^GPU \d+:", line)])


def apply_oc(oc, label):
    """Apply an OC dict with nvtool. Returns True on success."""
    exe = shutil.which("nvtool")
    if not exe:
        log.warning("OC %s: nvtool not found, OC not changed", label)
        return False
    cmds = oc_commands(oc, 0)
    if not cmds:  # one value per GPU: the commands need the GPU count
        count = gpu_count(exe)
        cmds = oc_commands(oc, count)
        if not cmds:
            log.warning("OC %s: GPU count unknown (nvtool --gpucount, nvidia-smi -L), per-GPU OC NOT applied: %s",
                        label, oc_label(oc))
            return False
    failed = []
    for cmd in cmds:
        try:
            r = subprocess.run([exe, "--quiet"] + cmd, capture_output=True, text=True, timeout=60)
            err = (r.stderr or r.stdout).strip()[:300] if r.returncode != 0 else None
        except (subprocess.TimeoutExpired, OSError) as e:  # a hung GPU can block nvtool
            err = str(e)
        if err is not None:
            failed.append(" ".join(cmd))
            log.warning("OC %s: nvtool %s failed: %s", label, " ".join(cmd), err)
    if failed:
        log.warning("OC %s partly applied (%d of %d nvtool commands failed): %s", label, len(failed),
                    len(cmds), oc_label(oc) or "driver defaults")
        return False
    log.info("OC %s applied: %s", label, oc_label(oc) or "driver defaults")
    return True


COMMAND_DIR = "/usr/local/bin"  # in the PATH of the shell and of the HiveOS web command box (rig2)
COMMAND_MARK = "# hiveswitch command"


def install_commands(bindir=None):
    """Shell commands `hiveswitch` and `hs` (hs only when no other hs command exists): run at
    every start, also after a self-update (which does not go through h-run.sh). Only a file
    of ours (marker line) is ever overwritten. Returns the names installed or kept."""
    bindir = bindir or COMMAND_DIR
    if os.name != "posix" or not os.path.isdir(bindir):
        return []
    body = '#!/bin/sh\n%s (made by hiveswitch)\nexec python3 %s "$@"\n' % (COMMAND_MARK, os.path.abspath(__file__))
    done = []
    for name in ("hiveswitch", "hs"):
        path = os.path.join(bindir, name)
        try:
            if os.path.lexists(path):
                with open(path) as f:
                    cur = f.read()
                if COMMAND_MARK not in cur:
                    continue  # someone else's command
                if cur == body:
                    done.append(name)
                    continue
            elif name == "hs":
                other = shutil.which("hs")
                if other and os.path.dirname(os.path.abspath(other)) != os.path.abspath(bindir):
                    continue
            with open(path, "w") as f:
                f.write(body)
            os.chmod(path, 0o755)
            done.append(name)
        except (OSError, UnicodeDecodeError) as e:
            log.warning("cannot install the %s command in %s (%s)", name, bindir, e)
    return done


# fields whose value can hang a GPU when raised (fatal Xid): kept per GPU in card_hints
TUNE_FATAL_FIELDS = ("core_offset", "core_lock", "mem_offset", "mem_lock")


def mark_interrupted_tune(state):
    """At start: a tuning saved as running (saved after each step) was cut short by a restart of
    hiveswitch (crash, reboot). Mark it so; returns True if it was."""
    tune = state.get("tune")
    if not (isinstance(tune, dict) and tune.pop("running", None)):
        return False
    tune["error"] = "interrupted (hiveswitch restarted during the tuning)"
    tune.pop("final", None)
    log.warning("OC tune %s was interrupted by a restart of hiveswitch; see --tune-status", tune.get("coin"))
    hive_message("warning", "hiveswitch: OC tuning of %s interrupted (hiveswitch restarted)" % tune.get("coin"))
    return True


XID_RE = re.compile(r"^\[\s*([\d.]+)\].*NVRM: Xid \(PCI:([0-9a-fA-F:.]+)\): (\d+)")


def gpu_xids():
    """NVIDIA driver errors from the kernel log: [(seconds since boot, PCI address, Xid code)].
    E.g. "NVRM: Xid (PCI:0000:03:00): 109, ... CTX SWITCH TIMEOUT" after a too high core clock."""
    try:
        out = subprocess.run(["dmesg"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    xids = []
    for line in out.splitlines():
        m = XID_RE.match(line)
        if m:
            xids.append((float(m.group(1)), m.group(2), int(m.group(3))))
    return xids


def gpu_signature():
    """'name, driver' per GPU from nvidia-smi joined by ';', or '' if unavailable or abnormal
    (an error or a line that is not 'name, driver', e.g. after a GPU fell off the bus)."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return ""
    try:
        res = subprocess.run([exe, "--query-gpu=name,driver_version", "--format=csv,noheader"],
                             capture_output=True, text=True, timeout=10)
    except Exception:
        return ""
    lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    if res.returncode or not lines or not all(re.match(r"^[^,]+,\s*\d+(\.\d+)+$", l) for l in lines):
        return ""
    return ";".join(lines)


def gpu_locks():
    """[(core lock MHz, mem lock MHz)] by GPU index from `nvtool --csv -d --clocksinfo`
    (lines "0;1875;810;"), None for a value that is not a number, [] if unavailable."""
    exe = shutil.which("nvtool")
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "--csv", "-d", "--clocksinfo"], capture_output=True, text=True,
                             timeout=20).stdout
    except Exception:
        return []
    num = lambda x: int(x) if re.match(r"^\d+$", x.strip()) else None
    locks = {}
    for line in out.splitlines():
        f = line.strip().split(";")
        if len(f) >= 3 and re.match(r"^\d+$", f[0]):
            locks[int(f[0])] = (num(f[1]), num(f[2]))
    return [locks.get(i, (None, None)) for i in range(max(locks) + 1)] if locks else []


def gpu_buses():
    """PCI bus number (int) of each GPU, by nvidia-smi index (= nvtool index), or []."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "--query-gpu=pci.bus", "--format=csv,noheader"],
                             capture_output=True, text=True, timeout=10).stdout
        return [int(x.strip(), 16) for x in out.splitlines() if x.strip()]
    except Exception:
        return []


def xid_culprits(xids):
    """The Xids that caused the error. With one CUDA context for all GPUs (forge, KRig), one GPU's
    error (e.g. Xid 109 on 03:00) is followed by Xid 31 (MMU fault) on every other GPU: when the
    batch has other codes, the Xid 31 are consequences."""
    cause = [x for x in xids if x[2] != 31]
    return cause or list(xids)


def xid_text(xids, buses):
    """[(t, '0000:03:00', 109), (t, '0000:04:00', 31)], GPU buses
    -> 'Xid 109 on 03:00 (GPU0); Xid 31 on 1 other GPU follows from it'."""
    idx = {b: i for i, b in enumerate(buses)}
    cause = xid_culprits(xids)
    out = set()
    for _, pci, code in cause:
        i = idx.get(xid_bus(pci))
        out.add("Xid %d on %s%s" % (code, pci.replace("0000:", ""), "" if i is None else " (GPU%d)" % i))
    text = ", ".join(sorted(out))
    others = {xid_bus(p) for _, p, _ in xids} - {xid_bus(p) for _, p, _ in cause}
    if others:
        text += "; Xid 31 on %d other GPU%s follows from it" % (len(others), "s" if len(others) > 1 else "")
    return text


def xid_bus(pci):
    """'0000:03:00' (Xid line) -> 3."""
    try:
        return int(pci.split(":")[-2], 16)
    except (IndexError, ValueError):
        return None


def per_gpu_hashrate(stats, buses):
    """Miner stats (HiveOS format: "hs" in "hs_units", default khs, in the order of "bus_numbers",
    decimal) -> hashrate in H/s per GPU index (nvtool order), None where unknown."""
    n = len(buses)
    out = [None] * n
    if not isinstance(stats, dict) or not isinstance(stats.get("hs"), list):
        return out
    mult = {"hs": 1.0, "khs": 1e3, "mhs": 1e6, "ghs": 1e9, "ths": 1e12}.get(str(stats.get("hs_units") or "khs").lower(), 1e3)
    hs = [v * mult if isinstance(v, (int, float)) else None for v in stats["hs"]]
    bn = stats.get("bus_numbers")
    if isinstance(bn, list) and len(bn) == len(hs):
        idx = {b: i for i, b in enumerate(buses)}
        for b, v in zip(bn, hs):
            if b in idx:
                out[idx[b]] = v
    elif len(hs) == n:
        out = hs
    return out


class OcTuner(object):
    """Finds, GPU by GPU, the highest stable clock for one OC field ("core": core_lock, or core
    offset without a lock; "mem": mem_lock or mem offset). The power limit is the one given
    and never changed. Rounds: measure the starting OC, then raise every still-climbing GPU
    one step per round. A GPU stops climbing when:
      - it fails (GPU error, no hashrate): kept one step below its last stable value (margin),
      - its hashrate no longer rises (clock capped by power or temperature): last stable value,
      - it reached max_steps.
    GPUs in keep (indexes) stay at their starting value the whole time, even after a GPU error.
    Then the final values run a long validation; a GPU failing there goes one step down.
    result() returns "next" (apply oc() and measure again), "done" or "abort"."""

    MIN_GAIN = 0.002       # score gain needed to keep a step (0.2 %)
    MAX_FAILS = 8          # failures in total before giving up
    MAX_VALIDATIONS = 3
    TEMP_FINE = 70         # automatic tuning: a GPU this hot (C) goes on with the fine step only,
    TEMP_STOP = 75         # and stops climbing at this temperature (the step is not kept)

    def __init__(self, base, gpus, what="core", max_steps=10, step=None, keep=(), field=None, direction=1,
                 score=None, max_loss=None, validate=True, min_value=None, fine=None, max_value=None,
                 near=None, hot=None, max_fails=None):
        """Tuning v2 (AutoTuner) also uses it to go down: direction=-1 on field "core_lock" or "pl",
        keeping a step while score(hashrate, watts) rises and the hashrate stays within max_loss
        (a fraction) of the starting one; validate=False ends without the long validation run.
        Tuning v3: fine (a smaller step) makes the steps decrease: a GPU climbs by step until a
        step fails or brings nothing, then goes on from its last good value with half the step,
        down to fine; only a failure at the fine step ends its climb. max_steps=None: no step
        cap (the GPU's limit, the temperature, max_value or the caller's time budget end it).
        near: per GPU, a value known to fail (another algo's tuning): fine steps from there.
        hot: per GPU, True to use the fine step from the start."""
        norm = normalize_oc(base)
        locked = lambda f: any(int(x) > 0 for x in norm[f].split())
        if field:
            self.field, self.step = field, {"pl": 10, "core_lock": 15, "mem_lock": 25}.get(field, 15)
        elif what == "core":
            self.field, self.step = ("core_lock", 15) if locked("core_lock") else ("core_offset", 15)
        elif what == "mem":
            self.field, self.step = ("mem_lock", 25) if locked("mem_lock") else ("mem_offset", 100)
        else:
            raise HiveSwitchError("tune: what=%r, expected core or mem" % what)
        if step:
            self.step = int(step)
        self.fine = int(fine) if fine else self.step
        self.gstep = [self.fine if hot and i < len(hot) and hot[i] else self.step for i in range(gpus)]
        self.max_value, self.near = max_value, list(near) if near else None
        self.ceiling = None  # per GPU, a value that hung it (fatal Xid) before: stay 2 fine steps below
        self.max_fails = max_fails or self.MAX_FAILS
        self.fail_at = [None] * gpus  # lowest value that failed (going up)
        self.direction, self.score_fn, self.max_loss = direction, score, max_loss
        self.do_validate, self.min_value = validate, min_value
        self.best_score = [None] * gpus
        self.base, self.n, self.max_steps = norm, gpus, max_steps
        v = norm[self.field].split()
        self.start = [int(v[min(i, len(v) - 1)]) for i in range(gpus)]
        self.good, self.cur = list(self.start), list(self.start)
        self.best = [None] * gpus
        self.first = [None] * gpus
        self.state = ["climb"] * gpus
        self.why = [""] * gpus
        self.keep = {i for i in keep if 0 <= i < gpus}
        for i in self.keep:
            self.state[i], self.why[i] = "kept", "kept at %d" % self.start[i]
        self.steps = [0] * gpus
        self.fails = [0] * gpus
        self.phase = "base"
        self.retried = False
        self.validations = 0
        self.error = None

    def oc(self):
        d = dict(self.base)
        d[self.field] = " ".join(str(x) for x in self.cur)
        return d

    def final_oc(self):
        d = dict(self.base)
        d[self.field] = " ".join(str(x) for x in self.good)
        return d

    def start_from_readings(self, w, mhz):
        """Going down: start where the GPU really runs. A power limit above the draw, or no core
        lock, changes nothing: the first step down starts from the draw (5 W up) or from the core
        clock measured (15 MHz bins), not from a value with no effect."""
        for i in range(self.n):
            if i in self.keep:
                continue
            if self.field == "pl" and w and w[i]:
                drawn = int(-(-w[i] // 5) * 5)
                if drawn < self.good[i]:
                    self.start[i] = self.good[i] = max(self.min_value or 0, drawn)
            elif self.field == "core_lock" and self.good[i] <= 0:
                if mhz and mhz[i]:
                    self.start[i] = self.good[i] = int(mhz[i]) // 15 * 15
                else:
                    self.state[i], self.why[i] = "max", "core clock unknown"

    def _up(self):
        for i in range(self.n):
            self.cur[i] = self.good[i]
            if self.state[i] != "climb":
                continue
            if self.max_steps is not None and self.steps[i] >= self.max_steps:
                self.state[i], self.why[i] = "max", "%d steps" % self.max_steps
                continue
            near = self.near[i] if self.near and i < len(self.near) else None
            if near is not None and self.direction > 0 and self.good[i] + 2 * self.gstep[i] >= near:
                self.gstep[i] = self.fine  # close to where this GPU failed on another algo
            nxt = self.good[i] + self.gstep[i] * self.direction
            c = self.ceiling[i] if self.ceiling and i < len(self.ceiling) else None
            if c is not None and self.direction > 0:
                lim = c - 2 * self.fine
                if nxt > lim and self.gstep[i] > self.fine:
                    self.gstep[i] = self.fine
                    nxt = self.good[i] + self.fine
                if nxt > lim:
                    self.state[i], self.why[i] = "max", "hung the GPU at %d before" % c
                    continue
            if self.max_value is not None and nxt > self.max_value and self.gstep[i] > self.fine:
                self.gstep[i] = self.fine
                nxt = self.good[i] + self.fine * self.direction
            if self.max_value is not None and nxt > self.max_value:
                self.state[i], self.why[i] = "max", "driver limit %d" % self.max_value
                continue
            if self.min_value is not None and nxt < self.min_value and self.gstep[i] > self.fine:
                self.gstep[i] = self.fine
                nxt = self.good[i] + self.fine * self.direction
            if self.min_value is not None and nxt < self.min_value:
                self.state[i], self.why[i] = "max", "floor %d" % self.min_value
                continue
            self.cur[i] = nxt
            self.steps[i] += 1
        if "climb" not in self.state:
            self.phase = "validate"

    def _finer(self, i):
        """Coarse step that failed or brought nothing: go on from the last good value with half
        the step (not below fine). False when already at the fine step."""
        if self.gstep[i] <= self.fine:
            return False
        half = self.gstep[i] // 2 // self.fine * self.fine
        self.gstep[i] = max(self.fine, half)
        return True

    def _fail(self, i, why):
        self.fails[i] += 1
        if self.direction > 0 and (self.fail_at[i] is None or self.cur[i] < self.fail_at[i]):
            self.fail_at[i] = self.cur[i]
        if self._finer(i):  # tuning v3: not the GPU's limit yet, only a too big step
            self.why[i] = "%s, finer steps" % why
            return
        self.good[i] -= self.fine * self.direction
        self.state[i], self.why[i] = "failed", why

    def finish(self, why="time budget"):
        """Stop climbing now (automatic tuning out of time): every GPU keeps its last good value."""
        for i in range(self.n):
            if self.state[i] == "climb":
                self.state[i], self.why[i] = "max", why
            self.cur[i] = self.good[i]
        self.phase = "validate"

    def score(self, h, w):
        """The value a step must raise: the hashrate, or score(hashrate, watts) when given (and
        the GPU's watts are known)."""
        if self.score_fn and w:
            return self.score_fn(h, w)
        return h

    def result(self, hs, bad=(), unattributed=None, w=None, mhz=None, temp=None, **_):
        bad = set(bad)
        w = list(w or [None] * self.n)
        temp = list(temp or [None] * self.n)
        if unattributed and not bad:
            if not self.retried:  # once: could be the pool or a fluke
                self.retried = True
                return "next"
            changed = {i for i in range(self.n) if self.cur[i] != self.good[i]}
            bad = changed if self.phase == "climb" and changed else set(range(self.n)) - self.keep
        self.retried = False
        for i in bad & self.keep:  # never lowered: the GPU error is only reported
            self.why[i] = "kept at %d, %s" % (self.start[i], unattributed or "GPU error")
        if self.phase != "base":
            bad -= self.keep
        cut = bool(unattributed)  # round cut short: GPUs without a measurement are measured again
        why = unattributed or "GPU error"
        if self.phase == "base":
            if bad or any(not h for h in hs):
                self.error = "the starting OC is not stable (%s)" % why
                return "abort"
            self.best, self.first = list(hs), list(hs)
            self.best_score = [self.score(hs[i], w[i]) for i in range(self.n)]
            if self.direction < 0:
                self.start_from_readings(w, mhz)
            self.phase = "climb"
            self._up()
            return "done" if self.phase == "validate" and not self.do_validate else "next"
        if self.phase == "climb":
            for i in range(self.n):
                if i in bad:
                    self._fail(i, "%s at %d" % (why, self.cur[i]))
                elif self.state[i] != "climb":
                    continue
                elif not hs[i] and cut:
                    self.steps[i] -= 1  # same step again next round
                elif not hs[i]:
                    self._fail(i, "no hashrate at %d" % self.cur[i])
                elif self.direction > 0 and temp[i] is not None and temp[i] >= self.TEMP_STOP:
                    self.state[i], self.why[i] = "max", "%d C at %d" % (temp[i], self.cur[i])
                elif self.max_loss is not None and hs[i] < self.first[i] * (1 - self.max_loss):
                    if not self._finer(i):
                        self.state[i], self.why[i] = "flat", "hashrate -%.1f %% at %d" % (
                            (1 - hs[i] / self.first[i]) * 100, self.cur[i])
                elif self.score(hs[i], w[i]) < self.best_score[i] + abs(self.best_score[i]) * self.MIN_GAIN:
                    if not self._finer(i):
                        self.state[i], self.why[i] = "flat", "no gain at %d" % self.cur[i]
                else:
                    self.good[i], self.best[i] = self.cur[i], hs[i]
                    self.best_score[i] = self.score(hs[i], w[i])
                    if self.direction > 0 and temp[i] is not None and temp[i] >= self.TEMP_FINE:
                        self.gstep[i] = self.fine
            if sum(self.fails) >= self.max_fails:
                self.error = "%d failures" % sum(self.fails)
                return "abort"
            self._up()
            if self.phase == "validate" and not self.do_validate:
                return "done"
            return "next"
        # validate
        if bad or any(not h for h in hs):
            for i in range(self.n):
                if i in bad or (not hs[i] and not cut):
                    self._fail(i, "%s in validation at %d" % (why, self.cur[i]))
            self.validations += 1
            self.cur = list(self.good)
            if self.validations >= self.MAX_VALIDATIONS or sum(self.fails) >= self.max_fails:
                self.error = "still unstable after %d validations" % self.validations
                return "abort"
            return "next"
        self.best = list(hs)
        return "done"

    def summary(self, last=None):
        """One line per GPU: start -> result, or (failed tuning) the start and the last value tried."""
        out = []
        for i in range(self.n):
            gain = ""
            if self.first[i] and self.best[i]:
                gain = " (%+.1f %%)" % ((self.best[i] / self.first[i] - 1) * 100)
            if last:
                val = "%d, last tried %s, best hashrate%s" % (self.start[i], last[i] if i < len(last) else "?",
                                                               gain or " -")
            else:
                val = "%d -> %d%s" % (self.start[i], self.good[i], gain)
            out.append("GPU%d %s %s, %s" % (i, self.field, val, self.why[i] or self.state[i]))
        return out


def per_gpu_values(oc, field, n):
    """One int per GPU from an OC field ("1860 1875" or "1875" for all)."""
    v = normalize_oc(oc)[field].split()
    return [int(v[min(i, len(v) - 1)]) for i in range(n)]


class OcProbe(object):
    """Tuning v2, first stage: what limits the algo on these GPUs. Rounds: the starting OC, the
    core 60 MHz higher, the memory faster (unlocked if locked, else +500 MHz offset). Profile:
    "core" or "memory" (the hashrate follows that clock), "both", "power" (neither helps and the
    driver caps the power) or "flat". Same interface as OcTuner (oc, result, summary...)."""

    SIG = 0.01  # a clock matters when raising it gives 1 % or more

    def __init__(self, base, gpus, keep=()):
        self.base, self.n, self.keep = normalize_oc(base), gpus, {i for i in keep if 0 <= i < gpus}
        self.field, self.step, self.phase = "probe", 0, "probe"
        core_locks = per_gpu_values(self.base, "core_lock", gpus)
        mem_locks = per_gpu_values(self.base, "mem_lock", gpus)
        mine = lambda new, old: [old[i] if i in self.keep else new[i] for i in range(gpus)]
        if all(v > 0 for v in core_locks):
            core = ("core", "core +60 MHz", {"core_lock": mine([v + 60 for v in core_locks], core_locks)})
        else:
            offs = per_gpu_values(self.base, "core_offset", gpus)
            core = ("core", "core +60 MHz", {"core_offset": mine([v + 60 for v in offs], offs)})
        if any(v > 0 for v in mem_locks):
            mem = ("memory", "memory unlocked", {"mem_lock": mine([0] * gpus, mem_locks)})
        else:
            offs = per_gpu_values(self.base, "mem_offset", gpus)
            mem = ("memory", "memory +500 MHz", {"mem_offset": mine([v + 500 for v in offs], offs)})
        self.rounds = [("base", "starting OC", {}), core, mem]
        self.i, self.retried = 0, False
        self.hs, self.w, self.mhz, self.extra, self.failed = {}, {}, {}, {}, {}
        self.start, self.good = ["-"] * gpus, ["-"] * gpus
        self.cur = ["base"] * gpus
        self.first, self.best = [None] * gpus, [None] * gpus
        self.state, self.why = ["probe"] * gpus, [""] * gpus
        self.profile, self.error = None, None

    def oc(self):
        d = dict(self.base)
        for f, v in self.rounds[self.i][2].items():
            d[f] = " ".join(str(x) for x in v)
        return d

    def final_oc(self):
        return dict(self.base)

    def result(self, hs, bad=(), unattributed=None, w=None, mhz=None, extra=None, **_):
        key = self.rounds[self.i][0]
        if bad or unattributed or not all(hs[i] for i in range(self.n) if i not in self.keep):
            if self.i == 0:
                if unattributed and not self.retried:
                    self.retried = True
                    return "next"
                self.error = "the starting OC is not stable (%s)" % (unattributed or "GPU error")
                return "abort"
            self.failed[key] = unattributed or "GPU error"  # no headroom on that clock
        else:
            self.hs[key], self.w[key] = list(hs), list(w or [])
            self.mhz[key], self.extra[key] = list(mhz or []), dict(extra or {})
            if self.i == 0:
                self.first, self.best = list(hs), list(hs)
        self.retried = False
        self.i += 1
        if self.i < len(self.rounds):
            self.cur = [self.rounds[self.i][0]] * self.n
            return "next"
        self.profile = self.make_profile()
        self.state = [self.profile["kind"]] * self.n
        self.phase = "done"
        return "done"

    def gain(self, key):
        """Hashrate change of a round against the start (fraction), on the GPUs not kept; None if
        the round failed."""
        if key not in self.hs:
            return None
        idx = [i for i in range(self.n) if i not in self.keep and self.hs[key][i] and self.hs["base"][i]]
        base = sum(self.hs["base"][i] for i in idx)
        return sum(self.hs[key][i] for i in idx) / base - 1 if base else None

    def make_profile(self):
        core, mem = self.gain("core"), self.gain("memory")
        ex = self.extra.get("base") or {}
        pcap = ex.get("pcap") or []
        capped = bool(pcap) and median([x for x in pcap if x is not None] or [0]) >= 0.3
        c, m = (core or 0) >= self.SIG, (mem or 0) >= self.SIG
        kind = "both" if c and m else "core" if c else "memory" if m else "power" if capped else "flat"
        return {"kind": kind, "core": core, "memory": mem, "power_capped": capped,
                "mem_util": ex.get("memutil"), "failed": dict(self.failed)}

    def summary(self, last=None):
        p = self.profile or {}
        pct = lambda g, key: ("%+.1f %%" % (g * 100)) if g is not None else "failed (%s)" % self.failed.get(key, "?")
        out = ["%s: %s" % (label, pct(self.gain(key), key)) for key, label, _ in self.rounds[1:]]
        if p:
            out.append("profile: %s%s" % (p["kind"], ", power capped by the driver" if p["power_capped"] else ""))
        return out


class OcValidate(object):
    """Tuning v2, last stage: one long run of the final OC. A GPU failing there goes one step back
    on the last field the tuning changed on it; still failing after 3 runs: abort."""

    MAX_VALIDATIONS = 3

    def __init__(self, base, gpus, history, keep=()):
        self.base, self.n, self.history = normalize_oc(base), gpus, list(history)
        self.keep = {i for i in keep if 0 <= i < gpus}
        self.field, self.step = (history[-1][0], history[-1][1]) if history else ("pl", 0)
        self.phase, self.validations, self.retried, self.error = "validate", 0, False, None
        self.start = per_gpu_values(self.base, self.field, gpus)
        self.good, self.cur = list(self.start), list(self.start)
        self.first, self.best = [None] * gpus, [None] * gpus
        self.state, self.why = ["validate"] * gpus, [""] * gpus

    def oc(self):
        return dict(self.base)

    def final_oc(self):
        return dict(self.base)

    def result(self, hs, bad=(), unattributed=None, **_):
        bad = set(bad) - self.keep
        if not bad and not unattributed and all(hs[i] for i in range(self.n) if i not in self.keep):
            self.first, self.best, self.phase = list(hs), list(hs), "done"
            return "done"
        if unattributed and not bad:
            if not self.retried:
                self.retried = True
                return "next"
            bad = set(range(self.n)) - self.keep
        bad |= {i for i in range(self.n) if i not in self.keep and not hs[i] and not unattributed}
        self.retried = False
        self.validations += 1
        if not self.history or self.validations >= self.MAX_VALIDATIONS:
            self.error = "still unstable after %d validations" % self.validations
            return "abort"
        for field, step, direction in reversed(self.history):  # the last change made, one step back
            vals = per_gpu_values(self.base, field, self.n)
            for i in bad:
                vals[i] -= step * direction
                self.why[i] = "%s one step back after a failure in validation" % field
            self.base[field] = " ".join(map(str, vals))
            break
        self.good = self.cur = per_gpu_values(self.base, self.field, self.n)
        return "next"

    def summary(self, last=None):
        return ["GPU%d validation: %s" % (i, self.why[i] or self.phase) for i in range(self.n)]


class OcChoice(object):
    """Tuning v3: tries a few values of one field, one per round on every GPU (e.g. the memory
    clocks the driver can lock, from the highest down); each GPU keeps the value with the best
    score, if it beats its start by OcTuner.MIN_GAIN. A GPU error or no hashrate on a value only
    rules that value out for that GPU. Same interface as OcTuner."""

    MIN_GAIN = OcTuner.MIN_GAIN

    def __init__(self, base, gpus, field, values, keep=(), score=None):
        self.base, self.n, self.field = normalize_oc(base), gpus, field
        self.values, self.keep = list(values), {i for i in keep if 0 <= i < gpus}
        self.score_fn = score
        self.start = per_gpu_values(self.base, field, gpus)
        self.good, self.cur = list(self.start), list(self.start)
        self.first, self.best, self.best_score = [None] * gpus, [None] * gpus, [None] * gpus
        self.state = ["kept" if i in self.keep else "climb" for i in range(gpus)]
        self.why = [""] * gpus
        self.phase, self.i, self.retried, self.error = "base", -1, False, None
        self.step, self.fine, self.direction, self.fail_at = 0, 0, -1, [None] * gpus

    def oc(self):
        d = dict(self.base)
        d[self.field] = " ".join(str(x) for x in self.cur)
        return d

    def final_oc(self):
        d = dict(self.base)
        d[self.field] = " ".join(str(x) for x in self.good)
        return d

    def score(self, h, w):
        return self.score_fn(h, w) if self.score_fn and w else h

    def result(self, hs, bad=(), unattributed=None, w=None, **_):
        bad = set(bad) - self.keep
        w = list(w or [None] * self.n)
        if unattributed and not bad:
            if not self.retried:
                self.retried = True
                return "next"
            bad = set(range(self.n)) - self.keep
        self.retried = False
        if self.phase == "base":
            if bad or any(not hs[i] for i in range(self.n) if i not in self.keep):
                self.error = "the starting OC is not stable (%s)" % (unattributed or "GPU error")
                return "abort"
            self.first, self.best = list(hs), list(hs)
            self.best_score = [self.score(hs[i], w[i]) if hs[i] else None for i in range(self.n)]
            self.phase = "climb"
        else:
            v = self.values[self.i]
            for i in range(self.n):
                if i in self.keep:
                    continue
                if i in bad or not hs[i]:
                    self.why[i] = "%s at %d" % (unattributed or "GPU error" if i in bad else "no hashrate", v)
                    continue
                sc = self.score(hs[i], w[i])
                if sc > self.best_score[i] + abs(self.best_score[i]) * self.MIN_GAIN:
                    self.good[i], self.best[i], self.best_score[i] = v, hs[i], sc
                    self.why[i] = ""
        self.i += 1
        if self.i < len(self.values):
            self.cur = [self.start[i] if i in self.keep else self.values[self.i] for i in range(self.n)]
            return "next"
        self.cur = list(self.good)
        self.state = ["kept" if i in self.keep else "chosen" for i in range(self.n)]
        self.phase = "validate"
        return "done"

    def summary(self, last=None):
        out = []
        for i in range(self.n):
            gain = ""
            if self.first[i] and self.best[i]:
                gain = " (%+.1f %%)" % ((self.best[i] / self.first[i] - 1) * 100)
            out.append("GPU%d %s %s -> %s%s, tried %s%s" % (i, self.field, self.start[i], self.good[i], gain,
                                                         " ".join(map(str, self.values)),
                                                         "; " + self.why[i] if self.why[i] else ""))
        return out


class AutoTuner(object):
    """Automatic tuning ("--tune COIN --what auto", option autotune), v3: no setting to give.
      1. probe (OcProbe): which clock the algo needs;
      2. raise the clocks that help (the one that helps most first), decreasing steps (core 30
         then 15 MHz, memory offset 200 then 100), no step cap: a GPU climbs until it fails at
         the fine step, stops gaining, reaches 75 C or the driver's highest core clock;
      3. lower the core when the algo does not need it (same hashrate, fewer watts);
      4. goal "eco" (profit after electricity when the electricity price is known, else
         hashrate per watt): every step is scored that way; with the price known the memory is
         lowered too when the algo does not need it (never below the stock clock); then the
         power limit is lowered;
      5. one long validation run (OcValidate).
    hints (earlier tunings on these GPUs): "mem_offset_fail" (fine steps near it) and "temp_max"
    (a GPU that reached HOT C climbs by fine steps from the start). The caller's time budget
    (time_up) ends the climbing: the validation follows.
    Same interface as OcTuner; the stage running answers what is not defined here."""

    SIG = OcProbe.SIG
    HOT = 65

    def __init__(self, base, gpus, goal="perf", keep=(), eco_score=None, pl_min=100, priced=False,
                 hints=None, core_max=None, mem_locks=None):
        if goal not in ("perf", "eco"):
            raise HiveSwitchError("tune: goal=%r, expected perf or eco" % goal)
        self.goal, self.n, self.keep, self.pl_min = goal, gpus, list(keep), pl_min
        self.eco_score = eco_score or (lambda h, w: h / w)
        self.priced, self.core_max = priced, core_max
        self.mem_locks = list(mem_locks or [])  # memory clocks the driver can lock, lower than stock
        hints = hints or {}
        temps = list(hints.get("temp_max") or [])
        self.hot = [i < len(temps) and temps[i] is not None and temps[i] >= self.HOT for i in range(gpus)]
        self.mem_fail = list(hints.get("mem_offset_fail") or []) or None
        self.core_fail = list(hints.get("core_offset_fail") or []) or None
        # values that hung a GPU (fatal Xid: reboot needed) on an earlier tuning, per field
        self.fatal = {f: list(hints.get(f + "_fatal") or []) or None for f in TUNE_FATAL_FIELDS}
        self.stage, self.stage_name = OcProbe(base, gpus, keep), "probe"
        self.plan, self.profile, self.error, self.seed = None, None, None, None
        self.stages, self.history, self.tuners = [], [], []
        self.out_of_time = False

    def __getattr__(self, name):  # field, phase, cur, start, good, oc()... of the stage running
        if name in ("stage", "__setstate__"):
            raise AttributeError(name)
        return getattr(self.stage, name)

    def time_up(self):
        """The time budget is spent: the stage climbing ends at its last good values, then the
        validation."""
        self.out_of_time = True

    def result(self, hs, bad=(), unattributed=None, **kw):
        action = self.stage.result(hs, bad, unattributed, **kw)
        if action == "next" and self.out_of_time and isinstance(self.stage, OcTuner) and self.stage.phase == "climb":
            self.stage.finish()
            action = "done"
        if action == "next":
            return action
        if action == "abort":
            self.error = "%s: %s" % (self.stage_name, self.stage.error)
            return "abort"
        self.stages.append((self.stage_name, self.stage.summary()))
        if self.stage_name == "validate":
            return "done"
        if self.stage_name == "probe":
            self.profile = self.stage.profile
            self.plan = self.make_plan()
            pr = self.stage  # the probe measured the starting OC: the next stage needs no base round
            if "base" in pr.hs:
                self.seed = (pr.hs["base"], pr.w.get("base"), pr.mhz.get("base"))
        elif isinstance(self.stage, OcTuner) and self.stage.good != self.stage.start:
            self.history.append((self.stage.field, self.stage.fine, self.stage.direction))
        if self.out_of_time:
            self.plan = []
        return self.next_stage(self.stage.final_oc())

    def make_plan(self):
        p = self.profile
        gain = {"core": p["core"] or 0, "mem": p["memory"] or 0}
        failed = {"core" if k == "core" else "mem" for k in p["failed"]}
        plan = ["raise %s" % d for d in sorted(gain, key=lambda d: -gain[d]) if gain[d] >= self.SIG and d not in failed]
        mem_unneeded = gain["mem"] < self.SIG and "mem" not in failed
        # memory locked low: fewer watts for the memory, more for the core when the power limit
        # holds it back (rig2, PRL at 280 W: mem 810 = +12 % over stock), or less electricity
        lock_low = mem_unneeded and self.mem_locks and (p.get("power_capped") or (self.goal == "eco" and self.priced))
        if lock_low:
            plan.insert(0, "lock mem low")
        if gain["core"] < self.SIG and "core" not in failed:
            plan.append("lower core")
        if self.goal == "eco":
            if self.priced and mem_unneeded and not lock_low:
                plan.append("lower mem")
            plan.append("lower pl")
        return plan

    def next_stage(self, base):
        while self.plan:
            name = self.plan.pop(0)
            stage = self.make_stage(name, base)
            if not stage:
                continue
            self.tuners.append(stage)
            seed, self.seed = self.seed, None
            if seed and stage.phase == "base":
                hs, w, mhz = seed
                if stage.result(list(hs), (), None, w=list(w or []) or None, mhz=list(mhz or []) or None) != "next":
                    self.stages.append((name, stage.summary()))  # nothing to climb
                    continue
            self.stage, self.stage_name = stage, name
            return "next"
        self.stage, self.stage_name = OcValidate(base, self.n, self.history, self.keep), "validate"
        return "next"

    def make_stage(self, name, base):
        common = {"keep": self.keep, "validate": False, "max_steps": None, "max_fails": 4 * self.n}
        score = None if self.goal == "perf" else self.eco_score
        mem_locked = any(v > 0 for v in per_gpu_values(base, "mem_lock", self.n))
        if name == "raise core":
            tu = OcTuner(base, self.n, "core", step=30, fine=15, hot=self.hot, score=score, **common)
            if tu.field == "core_lock":
                tu.max_value = self.core_max
            else:
                tu.near = self.core_fail
            return self.with_ceiling(tu)
        if name == "raise mem":  # memory offsets go far (+2000 and more on GDDR6X)
            if mem_locked:
                return self.with_ceiling(OcTuner(base, self.n, "mem", step=50, fine=25, hot=self.hot,
                                                 score=score, **common))
            return self.with_ceiling(OcTuner(base, self.n, "mem", step=200, fine=100, hot=self.hot,
                                             near=self.mem_fail, score=score, **common))
        if name == "lower core":  # not locked: first locked at the clock it runs at (OcTuner)
            loss = 0.005 if self.goal == "perf" else 0.05
            return OcTuner(base, self.n, field="core_lock", direction=-1, step=30, fine=15,
                           score=(lambda h, w: h / w) if self.goal == "perf" else self.eco_score,
                           max_loss=loss, min_value=900, **common)
        if name == "lock mem low":
            return OcChoice(base, self.n, "mem_lock", self.mem_locks, keep=self.keep, score=score)
        if name == "lower mem":  # electricity priced, the algo does not need the memory: fewer watts
            if mem_locked or not any(v > 0 for v in per_gpu_values(base, "mem_offset", self.n)):
                return None  # locked (already low) or at the stock clock: never below it
            return OcTuner(base, self.n, field="mem_offset", direction=-1, step=200, fine=100,
                           score=self.eco_score, max_loss=0.02, min_value=0, **common)
        if name == "lower pl":
            if not all(v > 0 for v in per_gpu_values(base, "pl", self.n)):
                return None
            return OcTuner(base, self.n, field="pl", direction=-1, step=10, fine=5, score=self.eco_score,
                           max_loss=0.10, min_value=self.pl_min, **common)
        return None

    def with_ceiling(self, tu):
        """A value that hung a GPU before is never tried again: the climb stops 2 fine steps
        below it, approached by fine steps."""
        c = self.fatal.get(tu.field)
        if c:
            c = (c + [None] * self.n)[:self.n]
            near = ((tu.near or []) + [None] * self.n)[:self.n]
            tu.ceiling = c
            tu.near = [min(x for x in (a, b) if x is not None) if (a is not None or b is not None) else None
                       for a, b in zip(near, c)]
        return tu

    def hints_found(self):
        """What this tuning learned about the GPUs, for the next ones: the lowest memory and core
        offsets that failed on each GPU (None: none failed)."""
        out = {}
        for field in ("mem_offset", "core_offset"):
            fail = [None] * self.n
            for tu in self.tuners:
                if tu.field == field and tu.direction > 0:
                    for i, v in enumerate(tu.fail_at):
                        if v is not None and (fail[i] is None or v < fail[i]):
                            fail[i] = v
            out[field + "_fail"] = fail
        return out

    def summary(self, last=None):
        out = []
        for name, lines in self.stages + ([] if self.stages and self.stages[-1][0] == self.stage_name
                                           else [(self.stage_name + " (running)", self.stage.summary(last))]):
            out.append("%s:" % name)
            out += ["  " + x for x in lines]
        return out


def parse_supported_mem_clocks(text):
    """`nvidia-smi -q -d SUPPORTED_CLOCKS` -> {memory clock: highest graphics clock with it} per GPU
    (a list). Read on rig2 (3080, driver 580): memory 9501, 9251, 5001, 810 with graphics up to
    2100 MHz, 405 with graphics up to 420 only."""
    gpus, cur, mem = [], None, None
    for line in (text or "").splitlines():
        if re.match(r"^GPU [0-9A-Fa-f:.]+\s*$", line.strip()):
            cur = {}
            gpus.append(cur)
            continue
        m = re.match(r"^\s*(Memory|Graphics)\s*:\s*(\d+)\s*MHz", line)
        if not m or cur is None:
            continue
        if m.group(1) == "Memory":
            mem = int(m.group(2))
            cur.setdefault(mem, 0)
        elif mem is not None:
            cur[mem] = max(cur[mem], int(m.group(2)))
    return gpus


def gpu_mem_locks(min_core=1000):
    """Memory clocks (MHz) every GPU can lock, below its highest one, with which the core can still
    run at min_core MHz or more, highest first (rig2 3080: 9251, 5001, 810). [] if unknown."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "-q", "-d", "SUPPORTED_CLOCKS"], capture_output=True, text=True,
                             timeout=20).stdout
    except Exception:
        return []
    gpus = parse_supported_mem_clocks(out)
    if not gpus or not all(gpus):
        return []
    common = set.intersection(*[{m for m, g in x.items() if g >= min_core} for x in gpus])
    top = min(max(x) for x in gpus)
    return sorted((m for m in common if m < top), reverse=True)


def gpu_core_max():
    """Highest core clock (MHz) the driver allows on every GPU (nvidia-smi clocks.max.sm, 2280
    on a 3080, rig2), or None."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--query-gpu=clocks.max.sm", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout
        vals = [int(float(x.strip())) for x in out.splitlines() if x.strip()]
    except Exception:
        return None
    return min(vals) if vals else None


def gpu_extra_readings():
    """[(power capped: bool, memory use %, memory clock MHz)] by GPU index from nvidia-smi, for the
    OC tuning's probe, [] if unavailable. Fields checked on rig2 (driver 580): the
    clocks_throttle_reasons.* names are accepted (printed as clocks_event_reasons.*)."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "--query-gpu=clocks_throttle_reasons.sw_power_cap,utilization.memory,clocks.mem",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    res = []
    for line in out.splitlines():
        parts = [x.strip() for x in line.split(",")]
        try:
            res.append((parts[0].lower() == "active", int(float(parts[1])), int(float(parts[2]))))
        except (IndexError, ValueError):
            res.append(None)
    return res


def gpu_default_pl():
    """The driver's default power limit (W) of each GPU (nvidia-smi power.default_limit; 320 W on a
    RTX 3080 of rig2), [] if unavailable."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "--query-gpu=power.default_limit", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout
        return [int(float(x)) for x in out.split() if re.match(r"^[0-9.]+$", x)]
    except Exception:
        return []


def gpu_readings():
    """[(power W, temperature C, core clock MHz)] by GPU index from nvidia-smi, [] if unavailable."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "--query-gpu=power.draw,temperature.gpu,clocks.sm", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    res = []
    for line in out.splitlines():
        parts = [x.strip() for x in line.split(",")]
        try:
            res.append((float(parts[0]), int(float(parts[1])), int(float(parts[2]))))
        except (IndexError, ValueError):
            res.append(None)
    return res


def gpu_live():
    """What each GPU runs at now, by nvidia-smi index: [{"gpu", "bus" ('03:00'), "core", "mem" (MHz),
    "power", "pl" (W), "temp" (C), "fan" (%), "power_capped"}], a value None when the driver gives
    none ([N/A]); [] if nvidia-smi is unavailable. hs --oc shows it next to the OC asked for."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "--query-gpu=index,pci.bus,clocks.sm,clocks.mem,power.draw,power.limit,"
                              "temperature.gpu,fan.speed,clocks_throttle_reasons.sw_power_cap",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []

    def num(x):
        try:
            return float(x)
        except ValueError:
            return None
    res = []
    for line in out.splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) < 9 or not p[0].isdigit():
            continue
        try:
            bus = "%02x:00" % int(p[1], 16)
        except ValueError:
            bus = None
        v = [num(x) for x in p[2:8]]
        res.append({"gpu": int(p[0]), "bus": bus,
                    "core": None if v[0] is None else int(v[0]), "mem": None if v[1] is None else int(v[1]),
                    "power": v[2], "pl": None if v[3] is None else int(round(v[3])),
                    "temp": None if v[4] is None else int(v[4]), "fan": None if v[5] is None else int(v[5]),
                    "power_capped": p[8].lower() == "active"})
    return res


def gpu_live_text(gpus):
    """Lines of hs --oc for gpu_live(): 'GPU 0 (03:00): core 1860 MHz, mem 810 MHz, 299/300 W
    (power limit reached), 52 C, fan 100 %'."""
    if not gpus:
        return []
    out = ["Now on the GPUs (nvidia-smi):"]
    for g in gpus:
        parts = ["core %s MHz" % (g["core"] if g["core"] is not None else "?"),
                 "mem %s MHz" % (g["mem"] if g["mem"] is not None else "?")]
        if g["power"] is not None:
            parts.append("%d/%s W" % (round(g["power"]), g["pl"] if g["pl"] is not None else "?")
                         + (" (power limit reached)" if g["power_capped"] else ""))
        if g["temp"] is not None:
            parts.append("%d C" % g["temp"])
        if g["fan"] is not None:
            parts.append("fan %d %%" % g["fan"])
        out.append("  GPU %d%s: %s" % (g["gpu"], " (%s)" % g["bus"] if g["bus"] else "", ", ".join(parts)))
    return out


def gpu_power():
    """Total power draw (W) of the GPUs from nvidia-smi, or None if a GPU gives none."""
    r = gpu_readings()
    if not r or any(x is None for x in r):
        return None
    return sum(x[0] for x in r)


def tune_report(r, last=None):
    """Readable report of an OC tuning (running or finished): settings, result per GPU, the steps
    newest first (only the `last` ones when given: hs --tune-status, which stays readable in watch)."""
    if not r:
        return "No OC tuning yet. Start one with: --tune COIN --pl WATTS [--step MHz] [--minutes N]\n"
    hm = lambda t: time.strftime("%H:%M", time.localtime(t)) if t else "?"
    out = []
    start = r.get("started")
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(start)) if start else "?"
    if not r.get("running"):
        when += " -> %s" % hm(r.get("t"))
    out.append("OC tuning %s (%s), %s, %s min" % (r.get("coin"), r.get("algo", "?"), when, r.get("minutes", "?")))
    if r.get("field"):
        out.append("Settings: pl %s W (fixed), %s%s min per step + 1 min to settle, validation %s min"
                   % (r.get("pl"), "" if r.get("what") == "auto" else "%s step %s MHz, " % (r["field"], r.get("step")),
                      r.get("step_minutes"), r.get("validate_minutes")))
    if r.get("what") == "auto":
        p = r.get("profile") or {}
        pct = lambda g: "%+.1f %%" % (g * 100) if isinstance(g, (int, float)) else "?"
        out.append("Automatic tuning (%s)%s" % (r.get("goal") or "perf", ": the algo needs %s" % (
            {"core": "the core clock", "memory": "the memory clock", "both": "both clocks",
             "power": "power (neither clock helps)", "flat": "neither clock"}.get(p.get("kind"), p.get("kind")))
            if p else ""))
        if p:
            out.append("  (core %s, memory %s%s)" % (pct(p.get("core")), pct(p.get("memory")),
                                                    ", power capped" if p.get("power_capped") else ""))
        for name, lines in r.get("stages") or []:
            out.append("  %s:" % name)
            out += ["    %s" % x for x in lines]
    if r.get("running"):
        out.append("Status: running (%s%s)" % (r.get("stage") + ", " if r.get("stage") and r.get("stage") != r.get("phase")
                                               else "", r.get("phase")))
    elif r.get("line"):
        out.append("Status: done")
        out.append("Put in Extra config (one line):")
        out.append("  %s" % r["line"])
    else:
        out.append("Status: ended, %s. Your config OC is used (no OC to keep from this tuning)." % r.get("error"))
    start_v = r.get("start") or []
    final_v = (r.get("final") if r.get("running") or r.get("line") else r.get("last") or r.get("final")) or []
    first, best = r.get("first_hs") or [], r.get("best_hs") or []
    steps = r.get("steps") or []
    hs_label = None
    if (r.get("what") == "auto" or not any(first)) and steps:
        # automatic tuning: its first/best are those of its last stage; first step -> latest measure
        n = max(len(st.get("hs") or []) for st in steps)
        pick = lambda seq, i: next((st["hs"][i] for st in seq if i < len(st.get("hs") or []) and st["hs"][i]), None)
        first = [pick(steps, i) for i in range(n)]
        best = [pick(steps[::-1], i) for i in range(n)]
        hs_label = "first step -> latest"
    if start_v:
        out.append("")
        col = "now" if r.get("running") else "final" if r.get("line") else "last"
        out.append("GPU   bus    start  %-5s  hashrate %s" % (
            col, hs_label or "start -> %s" % ("best" if col == "last" else col)))
        for i in range(len(start_v)):
            bus = (r.get("buses") or [])[i] if i < len(r.get("buses") or []) else None
            a = first[i] if i < len(first) else None
            b = best[i] if i < len(best) else None
            gain = " (%+.1f %%)" % ((b / a - 1) * 100) if a and b else ""
            why = (r.get("why") or [""] * len(start_v))[i] or (r.get("states") or [""] * len(start_v))[i]
            out.append("GPU%-2d %s  %-5s  %-5s  %s -> %s%s, %s" % (
                i, "%02x:00" % bus if bus is not None else "?    ", start_v[i], final_v[i] if i < len(final_v) else "?",
                fmt_hashrate(a) if a else "-", fmt_hashrate(b) if b else "-", gain, why))
    if steps:
        out.append("")
        shown = steps[::-1][:last] if last else steps[::-1]
        out.append("Steps, newest first%s:" % (
            ", the last %d of %d (all: hs --tune-status --all)" % (len(shown), len(steps))
            if len(shown) < len(steps) else ""))
        out.append("(per GPU: clock set / real clock, hashrate, power, temperature)")
        for st in shown:
            ev = st.get("event")
            out.append("%s %s%s%s" % (hm(st.get("t")), st.get("phase"),
                                      " - %s on GPU %s" % (ev, ",".join(map(str, st.get("bad") or [])) or "?")
                                      if ev else "",
                                      " (steady after %d s)" % st["early"] if st.get("early") else ""))
            for i, v in enumerate(st.get("values") or []):
                g = lambda k: (st.get(k) or [None] * (i + 1))[i] if i < len(st.get(k) or []) else None
                h, w, c, m, lk = g("hs"), g("w"), g("temp"), g("mhz"), g("locks")
                note = "  <- failed" if i in (st.get("bad") or []) else ""
                if lk is not None and str(lk) != str(v):
                    note += "  (lock read %s)" % lk
                elif i in (st.get("relocked") or []):
                    note += "  (lock lost, set again)"
                out.append("  GPU%d %s / %s MHz  %s  %s  %s%s" % (
                    i, v, m if m else "?", fmt_hashrate(h) if h else "no hashrate" if i in (st.get("bad") or []) or not ev else "not measured", "%.0f W" % w if w else "? W",
                    "%d C" % c if c else "? C", note))
    return "\n".join(out) + "\n"


OC_LINE_NAMES = (("core_offset", "core"), ("core_lock", "core_lock"), ("mem_offset", "mem"),
                 ("mem_lock", "mem_lock"), ("pl", "pl"))


def oc_line(algo, oc, miner=None):
    """OC dict -> Extra config line: 'oc pearlhash core=180 core_lock=1890,1875 mem_lock=810 pl=280',
    'oc pearlhash miner=forge ...' when given a miner and another miner can mine the algo too."""
    norm = normalize_oc(oc)
    parts = ["%s=%s" % (short, ",".join(norm[name].split())) for name, short in OC_LINE_NAMES
             if norm[name] != "0"]
    algo_l = (algo or "").lower()
    if miner and sum(1 for m in MINERS.values() if algo_l in m["algos"]) > 1:
        parts.insert(0, "miner=%s" % miner)
    return " ".join(["oc", algo] + parts)


def oc_key(algo, miner=None):
    """Key of an OC per algo, or per algo and miner: 'pearlhash', 'pearlhash@forge'."""
    return "%s@%s" % (algo, miner) if miner else algo


def median(values):
    v = sorted(values)
    n = len(v)
    return (v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2.0) if n else 0.0


def redact(cmd):
    return cmd  # no secrets on the command line today (wallets are public); hook kept for later


# --------------------------------------------------------------------------- #
# Daemon
# --------------------------------------------------------------------------- #

class Daemon(object):
    EVAL_SEC = 300          # profitability check interval
    TICK_SEC = 5
    WARMUP_SEC = 300        # ignore hashrate samples right after a start
    SAMPLE_SEC = 60
    MIN_SAMPLES = 30        # samples before the measured hashrate replaces the configured one
    POOL_CHECK_SEC = 15
    POOL_DOWN_SEC = 240     # no hashrate this long after a start -> pool considered down
    SHARES_STALL_SEC = 1200  # hashing but no new accepted share this long -> pool considered down
    FAILBACK_SEC = 1800     # on a backup pool, try the main one again after this (doubles, max 4 h)
    BENCH_AFTER_SEC = 600   # benchmark only once the current coin has run this long
    BENCH_WARMUP_MIN_SEC = 45   # warm-up (DAG, ramp-up): at least this long after the first hashrate,
    BENCH_WARMUP_MAX_SEC = 240  # until the hashrate is stable (BENCH_STABLE_PCT over BENCH_STABLE_SEC),
    BENCH_STABLE_SEC = 60       # at most BENCH_WARMUP_MAX_SEC
    BENCH_STABLE_PCT = 2.0
    BENCH_MEASURE_SEC = 180
    BENCH_NO_HASH_SEC = 300
    BENCH_REFRESH_SEC = {"on": 30 * 86400, "full": 7 * 86400}  # measured again after (autobench mode)
    BENCH_RELEVANT = 0.5    # "on": only coins earning at least half of the top coin are measured again
    BENCH_RETRY_SEC = 24 * 3600
    BENCH_MAX_FAILS = 3     # automatic retries stop after this many failures in a row
    BENCH_VERSION = 2       # benchmark results from an older version are measured again
    TUNE_SETTLE_SEC = 60    # OC tuning: after the first hashrate, ignore this long
    TUNE_MEASURE_SEC = 180  # then measure this long per step
    TUNE_VALIDATE_SEC = 1800
    TUNE_NO_HASH_SEC = 180
    TUNE_LOCK_CHECK_SEC = 120  # read back the locked clocks every 2 min while measuring
    # A step fails on rejected shares only from this many in the step AND above this share of them:
    # miners count pool stale shares as rejected (KRig 1.8.2: 2 stale in 25 min on rig2, 0 rejected,
    # failed a 60 min validation at a stable OC); a GPU computing wrong gives many more.
    TUNE_REJ_MIN = 3
    TUNE_REJ_PCT = 2.0
    TUNE_MEASURE_MIN_SEC = 60  # automatic tuning: a step ends as soon as the hashrate is steady after
    TUNE_STEADY_SEC = 60       # this long: every GPU's median of the last 30 s within
    TUNE_STEADY_PCT = 0.1      # this % of the 30 s before (under half of OcTuner.MIN_GAIN)
    TUNE_AUTO_MAX_SEC = 4 * 3600  # automatic tuning: climbing ends after this, then the validation
    # Xids after which a GPU stays broken until a reboot (NVIDIA Xid catalog: 79 fallen off the
    # bus, 119/120 GSP timeout/error, 154 reset required; rig2 PRL tune: 13 -> 119 -> 154)
    XID_FATAL = (79, 119, 120, 154)
    TUNE_HEAL_MAX = 3     # GPU errors with a tuned OC: one step back each time, then the tuned OC is dropped
    power_cost = 0.0           # per kWh in the fiat of unit= ($ by default), 0: not deducted (set in __init__)
    units = DEFAULT_UNITS      # profit display (set in __init__)
    notify = NOTIFY_DEFAULTS   # optional HiveOS messages (set in __init__)
    share_mark = None
    rev_detail = {}
    banned = {}                # coins of option ban (set in __init__)
    verthash_dat = None        # option verthash_dat: Verthash data file (set in __init__)
    verthash_noted = False
    autotune = "off"           # option autotune (set in __init__)

    def __init__(self, config_path, api_port, switch_opts=None):
        self.cfg = load_config(config_path)
        self.worker = read_worker_name()
        self.verthash_dat = self.cfg["extra"].get("verthash_dat") or None
        self.coins = self.data_files(build_coins(self.cfg, self.worker))
        self.zpool = self.cfg["extra"].get("zpool")
        self.zpool_status = {}
        if self.zpool:
            self.refresh_zpool()
        # option ban=ZP-FIROPOW,XEL: coins never mined nor benchmarked (zpool algos added later too)
        ban = str((self.cfg["extra"].get("switch") or {}).get("ban") or "")
        self.ban = {b.upper() for b in re.split(r"[,\s]+", ban) if b}
        self.banned = {}  # banned coins: still listed by --bench-status
        if self.ban:
            banned = [k for k in list(self.coins) if k in self.ban]
            for k in banned:
                self.banned[k] = self.coins.pop(k)
            if not self.coins:
                raise HiveSwitchError("option ban=%s leaves no coin to mine" % ",".join(sorted(self.ban)))
            log.info("option ban: not mined nor benchmarked: %s", ", ".join(sorted(self.ban)))
            unknown = sorted(self.ban - set(banned))
            if unknown:
                log.warning("option ban: %s matches no coin (now)", ", ".join(unknown))
        opts = dict(self.cfg["extra"].get("switch") or {})
        opts.update(switch_opts or {})
        self.threshold = float(opts.get("threshold_pct", 5))
        self.confirm = int(opts.get("confirm_minutes", 30))
        self.hold = int(opts.get("min_hold_minutes", 60))
        self.force = (opts.get("force_coin") or "").upper() or None
        if self.force and self.force not in self.coins:
            raise HiveSwitchError("force_coin %s is not in coins (%s)" % (self.force, ", ".join(self.coins)))
        os.makedirs(DATA_DIR, exist_ok=True)
        self.state_path = os.path.join(DATA_DIR, "state.json")
        self.state = load_json(self.state_path, {})
        self.state.setdefault("measured", {})
        mark_interrupted_tune(self.state)
        self.api_port = api_port
        self.child = None
        self.stopping = False
        self.last_eval = 0
        self.ranking = None          # last profitability check: revs (BTC/day), btc_usd, hashrates, time
        self.btc_usd = (None, 0)     # (price, time fetched)
        self.last_sample = 0
        self.crashes = []
        self.lock = threading.Lock()
        self.update_every = update_interval(self.cfg["extra"].get("auto_update"))  # 0: off
        self.auto_update = self.update_every > 0
        self.autotune = str(opts.get("autotune") or "off").lower()
        if self.autotune not in ("off", "on", "perf", "eco"):
            raise HiveSwitchError("autotune=%r: off or on (perf or eco to force the goal)" % self.autotune)
        self.last_update_check = 0
        self.restart_after = False
        self.fee = DevFeeLedger(self.state, period=DEV_FEE_PERIOD_SEC)
        if not re.match(r"^hsf[0-9a-f]{8}$", str(self.state.get("fee_worker") or "")):
            self.state["fee_worker"] = new_fee_worker()
            save_json(self.state_path, self.state)
        self.fee_worker = self.state["fee_worker"]
        self.in_fee = False
        self.fee_retry_at = 0
        self.bench_retry_at = 0
        self.autobench = autobench_mode(opts.get("benchmark", "new"))  # automatic benchmarks, see AUTOBENCH_MODES
        disp = self.cfg["extra"].get("display") or {}
        self.units = Units(disp.get("unit"), disp.get("period"))  # profit display, fiat of the BTC price
        self.notify = parse_notify(self.cfg["extra"].get("notify"))
        cur = FIATS[self.units.fiat].strip()
        try:
            self.power_cost = float(str(opts.get("power_cost") or 0).replace(",", ".").strip().rstrip("$\u20ac\u00a3 "))
        except ValueError:
            raise HiveSwitchError("power_cost %r: expected the electricity price in %s/kWh, e.g. power_cost=0.15"
                                  % (opts.get("power_cost"), cur))
        if self.power_cost < 0:
            raise HiveSwitchError("power_cost: must be 0 or more (%s/kWh)" % cur)
        self.share_mark = None       # (child, accepted, rejected) at the last sample
        self.rev_detail = {}         # last check: per coin gross BTC/day, rejected ratio, watts, power cost
        self.oc_by_algo = {str(k).lower(): v for k, v in (self.cfg["extra"].get("oc") or {}).items()}
        for k, v in list(self.oc_by_algo.items()) + [(c, x["oc"]) for c, x in self.coins.items() if x.get("oc")]:
            if not isinstance(v, dict):
                raise HiveSwitchError("oc %s: expected an object like {\"mem_offset\": 2000}" % k)
            oc_commands(v, 1)  # validates the values
        # Unknown at start: the HiveOS OC was seen reset to stock clocks across a miner restart
        # (2026-12-01, nothing logged), so the first start always applies the OC it needs.
        self.oc_current = None
        self.bench = None            # running benchmark
        self.bench_queue = []        # benchmarks asked from the shell (--bench, GET /bench)
        self.tune = None             # running OC tuning
        self.tune_request = None
        self.check_gpus()
        self.state.pop("benchnow_done", None)  # older versions
        for k, m in (self.state.get("measured") or {}).items():
            if k in self.coins and isinstance(m, dict) and "miner" not in m:
                m["miner"] = legacy_miner(self.coins[k])
        failed = self.state.get("bench_failed") or {}
        for k in [k for k in failed if k not in self.coins]:
            del failed[k]  # coin removed or skipped: a fresh start when it comes back (new wallet, pool)
        self.url_idx = {}            # coin -> index of the pool URL in use
        self.pool_fails = 0          # consecutive pool failovers without a healthy pool
        self.failback_delay = self.FAILBACK_SEC
        self.backup_since = None
        self.last_pool_check = 0
        self.health = None
        self.xid_mark = max([x[0] for x in gpu_xids()] or [0])  # GPU errors already in the log

    # -- profitability ---------------------------------------------------- #
    def measure_ok(self, m, key):
        """Was this measurement taken with the OC and the miner this coin gets now?"""
        miner = (getattr(self, "coins", {}).get(key) or {}).get("miner")
        return self.oc_matches(m.get("oc"), key) and (not m.get("miner") or not miner or m["miner"] == miner)

    def hashrate(self, key):
        m = self.state["measured"].get(key)
        if m and m.get("n", 0) >= self.MIN_SAMPLES and self.measure_ok(m, key):
            return m["hs"]
        return self.coins[key]["hashrate_hs"]

    def refresh_zpool(self):
        """Fetch zpool's status and add its algos as coins. Returns the status ({} on error)."""
        try:
            self.zpool_status = http_get_json(ZPOOL_STATUS_URL)
        except Exception as e:
            log.warning("zpool: cannot read %s (%s)", ZPOOL_STATUS_URL, e)
            return {}
        new = self.data_files({k: c for k, c in zpool_coins(self.zpool, self.zpool_status, self.worker).items()
                               if k not in self.coins and k not in getattr(self, "banned", {})})
        for k in [k for k in new if k in getattr(self, "ban", ())]:
            self.banned[k] = new.pop(k)
        if new:
            self.coins.update(new)
            log.info("zpool: %d algos paid in %s to %s: %s", len(new), self.zpool.get("currency") or "BTC",
                     self.zpool["address"], ", ".join(sorted(new)))
        return self.zpool_status

    def data_files(self, coins):
        """Coins whose algo needs a data file the miner does not make: Verthash (verthash.dat,
        over 1 GB, made by VerthashMiner --gen-verthash-data or cpuminer-opt --verify) is only
        mined with 'option verthash_dat=/path/verthash.dat', passed to SRBMiner as
        --verthash-dat-path. Without it SRBMiner 3.9.2 stayed at 0 H/s with no error (rig2,
        2026-12-04). Returns coins without the ones left out."""
        out = {}
        for key, c in coins.items():
            if (c.get("algo") or "").lower() != "verthash":
                out[key] = c
            elif self.verthash_dat and os.path.isfile(self.verthash_dat):
                c = dict(c, extra_args=list(c.get("extra_args") or []) + ["--verthash-dat-path", self.verthash_dat])
                out[key] = c
            elif not self.verthash_noted:
                self.verthash_noted = True
                if self.verthash_dat:
                    log.warning("%s: verthash data file %s not found, skipped", key, self.verthash_dat)
                else:
                    log.info("%s: Verthash needs its data file verthash.dat, not supported without "
                             "'option verthash_dat=/path/verthash.dat' (see the README), skipped", key)
        return out

    def revenues(self):
        zstatus = self.refresh_zpool() if self.zpool else {}  # may add coins
        if len(self.coins) == 1:
            return {k: 1.0 for k in self.coins}
        try:
            wtm = http_get_json(WTM_COINS_URL).get("coins", {})
        except Exception as e:
            log.warning("WhatToMine: %s", e)
            wtm = {}
        self.wtm = wtm
        self.wtm_configured = set()
        out = {}
        for key, c in self.coins.items():
            if self.autobanned(key) and key != self.force:
                continue  # too many failed benchmarks: out until a manual --bench succeeds
            hs = self.hashrate(key)
            if not hs:
                if key == self.state.get("current"):
                    # being mined (first run, or OC changed): measured while it mines, no benchmark
                    log.info("%s: measuring its hashrate while it mines (%d min with the current OC), "
                             "no benchmark needed", key, self.MIN_SAMPLES * self.SAMPLE_SEC // 60)
                else:
                    log.warning("%s: no hashrate configured or measured, skipped (benchmark it: "
                                "hiveswitch.py --bench %s, or 'autobench on')", key, key)
                continue
            if c.get("source") == "zpool":
                st = zstatus.get(c["zpool_algo"])
                rev = zpool_revenue(st, hs) if st else None
                if rev is not None:
                    out[key] = rev
                continue
            entry = find_wtm_coin(wtm, key, c)
            if entry is None:
                log.warning("%s: not found on WhatToMine (set wtm_name)", key)
                continue
            self.wtm_configured.update(n for n, v in wtm.items() if v is entry)
            if entry.get("lagging"):
                log.warning("%s: WhatToMine data is lagging (stale), skipped this round", key)
                continue
            res = daily_revenue(entry, hs, c["pool_fee_pct"])
            if res:
                out[key] = res[1]
        return self.net_revenues(out)

    def watts(self, key):
        """GPU power draw (W) measured for a coin with its current OC, or None."""
        m = self.state["measured"].get(key)
        if m and m.get("w") and self.measure_ok(m, key):
            return m["w"]
        return None

    def net_revenues(self, gross):
        """Deduct rejected shares, the miner's developer fee and, with power_cost, the electricity of the GPUs. A coin without
        a power measurement is counted with the average draw of the measured ones (shown with ~)."""
        self.rev_detail = {}
        price = self.btc_price() if self.power_cost and gross else None
        if self.power_cost and gross and not price:
            log.warning("power_cost: no BTC price, electricity not deducted this round")
        known = {k: self.watts(k) for k in gross}
        ws = [w for w in known.values() if w]
        avg = sum(ws) / len(ws) if ws else None
        out = {}
        coins = getattr(self, "coins", {})
        for key, g in gross.items():
            rej = reject_ratio(self.state["measured"].get(key))
            d = {"gross": g, "rej": round(rej, 4)}
            mfee = coin_miner_fee(coins[key]) if key in coins else 0.0
            if mfee:
                d["mfee"] = mfee
            net = g * (1.0 - rej) * (1.0 - mfee / 100.0)
            w = known[key] or avg
            if w:
                d["w"] = round(w)
                if not known[key]:
                    d["w_est"] = True
                if price:
                    d["power_btc"] = power_cost_btc(w, self.power_cost, price)
                    net -= d["power_btc"]
            out[key] = net
            self.rev_detail[key] = d
        return out

    # -- child management ------------------------------------------------- #
    # -- overclocking ----------------------------------------------------- #
    def oc_for(self, job):
        """(label, OC dict) for a miner job.

        ("hive", None): the HiveOS (flight sheet) OC, for the flight sheet's algo.
        ("stock", {}): another algo without OC in Extra config: clocks back to the driver
        default (no offset, no lock), power limit of the flight sheet. The flight sheet OC is
        tuned for its own algo (e.g. memory locked at 810 MHz for Pearl) and would cripple others.
        """
        if job.get("oc"):
            return "%s" % job["key"], job["oc"]
        algo = (job.get("algo") or "").lower()
        own = oc_key(algo, job.get("miner"))
        if job.get("miner") and own in self.oc_by_algo:  # 'oc ALGO miner=..' wins over 'oc ALGO'
            return own, self.oc_by_algo[own]
        if algo in self.oc_by_algo:
            return algo, self.oc_by_algo[algo]
        tuned = self.tuned_entry(algo, job.get("miner"))[1]
        if tuned and tuned.get("oc"):
            return "tuned", tuned["oc"]  # automatic tuning (--what auto / autotune): no oc line for the algo
        fs_algo = ((self.cfg.get("flight_sheet") or {}).get("algo") or "").lower()
        if algo and fs_algo and algo != fs_algo:
            return "stock", {}
        return "hive", None

    def forced_miner(self, key):
        """The coin's miner when it is not the one hiveswitch picks for its algo and pool
        (e.g. 'coin PRL miner=forge'), else None: an OC line found for it then says miner=."""
        c = self.coins.get(key) or {}
        miner, algo = c.get("miner"), (c.get("algo") or "").lower()
        urls = c.get("urls") or [c.get("url") or ""]
        try:
            default = pick_miner(algo, urls[0])
        except Exception:
            default = None
        return miner if miner and miner != default else None

    def tuned_entry(self, algo, miner):
        """(key, entry) of the tuned OC for an algo and miner: tuned with that miner
        ('pearlhash@forge'), else one saved before 1.1.15 for the algo ('pearlhash'); (None, None)."""
        tuned = (self.state.get("tuned_oc") or {}) if isinstance(getattr(self, "state", None), dict) else {}
        for k in ([oc_key(algo, miner)] if miner else []) + [algo]:
            if tuned.get(k):
                return k, tuned[k]
        return None, None

    def oc_sig(self, key):
        label, oc = self.oc_for(self.coins[key])
        if label == "stock":
            return "stock"
        return json.dumps(normalize_oc(oc), sort_keys=True) if oc else "hive"

    def hive_oc(self):
        """The flight sheet OC (nvidia-oc.conf), normalized, or None if unreadable."""
        try:
            with open(NVIDIA_OC_CONF) as f:
                return normalize_oc(parse_hive_oc(f.read()))
        except (OSError, HiveSwitchError):
            return None

    def oc_matches(self, stored, key):
        """Was a measurement taken with the OC this coin gets now? Compares the applied values,
        so "hive" (flight sheet OC) matches an Extra config oc line with the same values."""
        cur = self.oc_sig(key)
        stored = stored or "hive"
        if stored == cur:
            return True
        if "stock" in (stored, cur):
            return False
        def values(sig):
            if sig == "hive":
                return self.hive_oc()
            try:
                return normalize_oc(json.loads(sig))
            except (ValueError, TypeError, AttributeError, HiveSwitchError):
                return None
        a, b = values(stored), values(cur)
        return a is not None and a == b

    def set_oc(self, job):
        label, oc = self.oc_for(job)
        # same source AND same values: "tuned" is one label for every algo and miner
        sig = json.dumps(normalize_oc(oc), sort_keys=True) if oc else None
        if label == self.oc_current and sig == getattr(self, "oc_current_sig", None):
            return
        if oc is None or label == "stock":
            try:
                with open(NVIDIA_OC_CONF) as f:
                    hive = parse_hive_oc(f.read())
            except OSError as e:
                log.warning("cannot read %s (%s), OC left as is", NVIDIA_OC_CONF, e)
                return
            if label == "stock" and hive.get("pl"):
                oc, label_txt = {"pl": hive["pl"]}, "stock clocks (no OC for %s in Extra config)" % job.get("algo")
            else:
                oc, label_txt = hive, "HiveOS (flight sheet)"
        else:
            label_txt = label
        apply_oc(oc, label_txt)
        self.oc_current, self.oc_current_sig = label, sig

    def launch(self, job):
        """Stop the running miner, set the OC for the job, start the job's miner."""
        binary = ensure_miner(job["miner"])
        with self.lock:
            if self.child:
                self.child.stop()
            self.set_oc(job)
            self.child = Child(job, binary, CHILD_API_PORT)

    def job(self, key):
        """Coin definition with the pool URL currently in use."""
        c = self.coins[key]
        return dict(c, url=c["urls"][self.url_idx.get(key, 0) % len(c["urls"])])

    def start(self, key, reason, record=True):
        if record and self.state.get("current") != key:
            self.url_idx[key], self.pool_fails, self.backup_since = 0, 0, None  # new coin: main pool first
        self.launch(self.job(key))
        now = time.time()
        self.health = {"ok": now, "acc": None, "acc_t": now, "shares": False}
        prev = self.state.get("current")
        self.state["current"] = key
        if not record:
            log.info("restarted %s (%s)", key, reason)
            return
        self.state["last_switch"] = time.time()
        clear_candidate(self.state)
        hist = self.state.setdefault("history", [])
        hist.append({"t": time.time(), "from": prev, "to": key, "reason": reason})
        self.state["history"] = hist[-50:]
        save_json(self.state_path, self.state)
        log.info("mining %s (%s)", key, reason)
        if prev and prev != key and self.notify["switch"]:
            hive_message("info", "hiveswitch: %s -> %s (%s)" % (prev, key, reason))

    def evaluate(self):
        current = self.state.get("current") if (self.child and self.child.alive()) else None
        if current not in self.coins:
            current = None
        try:
            revs = self.revenues()
        except Exception as e:
            log.warning("profitability check failed: %s", e)
            revs = {}
        if revs:
            price = self.btc_price()
            self.ranking = {"t": time.time(), "revs": revs, "btc_usd": price,
                            "hashrates": {k: self.hashrate(k) for k in revs},
                            "skipped": [k for k in self.coins if k not in revs],
                            "detail": dict(self.rev_detail)}
            ranked = sorted(revs.items(), key=lambda kv: -kv[1])
            if price:
                log.info("profit/%s: %s (BTC %.0f%s)", self.units.long, ", ".join(
                    "%s=%s (%.8f BTC/day)" % (k, self.units.money(v, price).rsplit("/", 1)[0], v)
                    for k, v in ranked), price, FIATS[self.units.fiat])
            else:
                log.info("BTC/day: %s", ", ".join("%s=%.8f" % kv for kv in ranked))
            self.announce_top(revs, price)
            for notice in (self.announce_close, self.announce_daily):
                try:
                    notice(time.time(), revs, price, current)
                except Exception as e:  # a notice must never stop the switching
                    log.warning("%s: %s", notice.__name__, e)
            self.record_profit(time.time(), revs, price, current)
            try:
                self.announce_new_coins(time.time(), price)
            except Exception as e:  # a notice must never stop the switching
                log.warning("new coins check: %s", e)
        try:
            self.announce_benches(revs, self.ranking.get("btc_usd") if revs and self.ranking else None)
        except Exception as e:
            log.warning("benchmark notice: %s", e)
        prev = self.state.get("current")
        if self.force:
            target, reason = (None, "forced") if current == self.force else (self.force, "force_coin %s" % self.force)
        elif current is None and prev in self.coins and revs and prev not in revs:
            # starting with no data for the coin mined before: never treat "no data" as "less profitable"
            target, reason = prev, "no profitability data for %s yet, starting on it" % prev
        else:
            target, reason = decide(current, revs, self.state, time.time(), self.threshold, self.confirm, self.hold)
        if target is None and current is None:
            prev = self.state.get("current")
            target = prev if prev in self.coins else next(iter(self.coins))
            reason = "no data, starting on %s" % target
        if target:
            self.start(target, reason)
        else:
            log.info("staying on %s: %s", current, reason)
            save_json(self.state_path, self.state)

    def bench_notice(self, key, revs, price):
        """'QUANTUS = 417.00 MH/s, 1052 W, 9.12$/day, #1 (was PRL 7.91$/day)' for the HiveOS message."""
        m = self.state["measured"].get(key) or {}
        parts = [fmt_hashrate(m.get("hs") or self.hashrate(key) or 0)]
        if m.get("w"):
            parts.append("%d W" % m["w"])

        def money(v):
            return self.units.money(v, price)
        if key in revs:
            ranked = sorted(revs, key=lambda k: -revs[k])
            parts.append(money(revs[key]))
            top = ranked[0]
            parts.append("#%d of %d" % (ranked.index(key) + 1, len(ranked)) +
                         ("" if top == key else " (top %s %s)" % (top, money(revs[top]))))
        else:
            parts.append("no profitability data yet")
        return "%s = %s" % (key, ", ".join(parts))

    def announce_benches(self, revs, price):
        """HiveOS message for each benchmark finished since the last check: hashrate, power, profit."""
        keys = self.state.pop("bench_notify", None)
        for key in keys or []:
            if key not in self.coins:
                continue
            text = self.bench_notice(key, revs, price)
            log.info("benchmark result: %s", text)
            if self.notify["bench"]:
                hive_message("info", "hiveswitch: benchmark " + text)

    def btc_price(self):
        """BTC price in USD, refreshed every 15 min; the last known price if the sources fail."""
        price, t = self.btc_usd
        if time.time() - t >= 900:
            new = fetch_btc_usd(self.units.fiat)
            if new:
                self.btc_usd = (new, time.time())
                price = new
            elif price is None:
                log.warning("BTC price in %s unavailable (Coinbase, CoinGecko): profits shown in BTC only",
                            self.units.fiat.upper())
        return price

    def announce_top(self, revs, price):
        """HiveOS message when another coin becomes the most profitable. Against flapping, only
        when it leads the previously announced coin by the switch threshold (or that coin is gone)."""
        if len(self.coins) < 2:
            return
        top, btc = max(revs.items(), key=lambda kv: kv[1])
        old = self.state.get("top_announced")
        if old == top:
            return
        if old in revs and btc < revs[old] + abs(revs[old]) * self.threshold / 100.0:
            return
        if old is not None and old not in revs and old in self.coins:
            return  # previous top not ranked this round (being measured again, data missing): wait
        self.state["top_announced"] = top
        if old is None:
            return  # first check ever: nothing changed
        def money(v):
            return self.units.money(v, price)
        was = " (was %s %s)" % (old, money(revs[old])) if old in revs else " (was %s)" % old
        if self.notify["top"]:
            hive_message("info", "hiveswitch: top coin %s %s%s" % (top, money(btc), was))
        log.info("top coin is now %s%s", top, was)

    CLOSE_REARM = 2.0  # a "close" message again once the gap went back over close x this

    def announce_close(self, now, revs, price, current=None):
        """option notify_close=N: HiveOS message when the second coin comes within N % of the top coin.
        Once per pair of coins until the gap is back over 2 x N (no message for every check)."""
        pct = self.notify["close"]
        if not pct or len(revs) < 2:
            return
        if current in self.coins and current not in revs:
            return  # the coin mined is being measured again: the ranking is incomplete
        (k1, b1), (k2, b2) = sorted(revs.items(), key=lambda kv: -kv[1])[:2]
        if b1 <= 0:
            return
        gap = (1 - b2 / b1) * 100
        pair = "/".join(sorted((k1, k2)))
        done = self.state.get("close_announced")
        if gap > pct * self.CLOSE_REARM or (done and done != pair and gap > pct):
            self.state.pop("close_announced", None)
            return
        if gap > pct or done == pair:
            return
        self.state["close_announced"] = pair
        text = "%s is %.1f %% behind %s (%s vs %s)" % (k2, gap, k1, self.units.money(b2, price),
                                                       self.units.money(b1, price))
        log.info("close race: %s", text)
        hive_message("info", "hiveswitch: " + text)

    DAILY_LATE_SEC = 3 * 3600  # daily ranking: not sent if hiveswitch starts more than 3 h after the time
    DAILY_MAX_COINS = 6

    def daily_text(self, now, revs, price, current=None):
        """'mining PRL 7.03$/day (24 h: 7.10$/day) | #1 PRL 7.03$/day, #2 QUANTUS 6.54$/day (-7%), ...'."""
        ranked = sorted(revs.items(), key=lambda kv: -kv[1])
        top = ranked[0][1]
        parts = []
        for i, (k, v) in enumerate(ranked[:self.DAILY_MAX_COINS], 1):
            delta = " (%+.0f%%)" % ((v / top - 1) * 100) if i > 1 and top > 0 else ""
            parts.append("#%d %s %s%s" % (i, k, self.units.money(v, price), delta))
        if len(ranked) > self.DAILY_MAX_COINS:
            parts.append("+%d more" % (len(ranked) - self.DAILY_MAX_COINS))
        mining = current or self.state.get("current")
        head = "mining %s" % (mining or "nothing")
        if mining in revs:
            head += " " + self.units.money(revs[mining], price)
        elif mining in self.coins:
            head += " (measuring, not ranked)"
        # what the rig earned over the last 24 h: each hour's coin mined, at that hour's profitability
        fiat = self.units.unit in FIATS
        got = [e["btc"][e["mining"]] * (e["usd"] if fiat else 1) for e in self.state.get("profit_hist") or []
               if e.get("t", 0) >= now - 86400 and e.get("mining") in (e.get("btc") or {})
               and (not fiat or (e.get("usd") and e.get("fiat", "usd") == self.units.fiat))]
        if len(got) >= 12:
            avg = sum(got) / len(got)
            head += " (last 24 h: %s)" % (self.units.money(avg, 1.0) if fiat else self.units.crypto(avg))
        return "%s | %s" % (head, ", ".join(parts))

    def announce_daily(self, now, revs, price, current=None):
        """option notify_daily=HH:MM: the ranking as a HiveOS message once a day, at that time of the rig's clock."""
        at = self.notify["daily"]
        if not at or not revs:
            return
        lt = time.localtime(now)
        late = (lt.tm_hour * 60 + lt.tm_min - (at[0] * 60 + at[1])) * 60
        day = time.strftime("%Y-%m-%d", lt)
        if late < 0 or late >= self.DAILY_LATE_SEC or self.state.get("daily_sent") == day:
            return
        if (current in self.coins and current not in revs
                and late < self.DAILY_LATE_SEC - 2 * self.EVAL_SEC):
            return  # the coin mined is measured again (new OC, ~30 min): wait for its profit
        self.state["daily_sent"] = day
        text = self.daily_text(now, revs, price, current)
        log.info("daily ranking: %s", text)
        hive_message("info", "hiveswitch daily: " + text)

    def top_label(self, current=None):
        """Short profit note for the HiveOS miner line (kept short: a long line pushes the
        total hashrate out of view in the HiveOS app). ' 8.01$/d' when the current coin is the
        most profitable, ' (top XEL 9.10$/d)' otherwise, ' measuring 12/30' while the coin mined
        is measured again (new OC or miner: not ranked for 30 min, and not left; samples taken of
        the 30 needed, none in the 5 min after a start), '' if unknown."""
        r = self.ranking
        if not r or not r["revs"] or len(self.coins) < 2:
            return ""
        if (current in self.coins and current not in r["revs"]
                and not (getattr(self, "bench", None) and self.bench["key"] == current)):
            # another coin would look like the top only because this one has no data
            m = (self.state.get("measured") or {}).get(current)
            n = m.get("n", 0) if m and self.measure_ok(m, current) else 0
            return " measuring %d/%d" % (min(n, self.MIN_SAMPLES), self.MIN_SAMPLES)
        key, btc = max(r["revs"].items(), key=lambda kv: kv[1])
        money = self.units.money(btc, r["btc_usd"], short=True) if r.get("btc_usd") or \
            self.units.unit not in FIATS else ""
        if key == current:
            return " " + money if money else ""
        return " (top %s%s)" % (key, " " + money if money else "")

    PROFIT_HIST_DAYS = 7
    NEW_COIN_TOP = 10              # WhatToMine top N watched for coins missing from the config
    NEW_COIN_REMIND_SEC = 30 * 86400

    NEW_COIN_FEE_PCT = 1.0  # pool fee assumed for a coin that is not in the config (estimates)

    def rig_algo_rates(self):
        """{WhatToMine algorithm: {"hs", "key", "algo", "w"}}: the hashrate of this rig on each algo
        it mines, from the coins of the config (measured, or hashrate= in Extra config)."""
        out = {}
        for key, c in self.coins.items():
            walgo = WTM_ALGOS.get((c.get("algo") or "").lower())
            if c.get("source") == "zpool" or not walgo:
                continue
            hs = self.hashrate(key)
            if hs and (walgo not in out or hs > out[walgo]["hs"]):
                out[walgo] = {"hs": hs, "key": key, "algo": c["algo"].lower(), "w": self.watts(key),
                              "mfee": coin_miner_fee(c)}
        return out

    def new_coins(self):
        """Coins missing from the config worth a look, [] without WhatToMine data, as dicts
        {"kind", "rank", "name", "e", "algo", ...}:
        - kind "rig": a WhatToMine coin of an algo this rig already mines, its profit estimated with
          the rig's own hashrate on that algo ("btc", net BTC/day; "from": the coin measured), when
          it would be in the top NEW_COIN_TOP of the rig's coins (configured + estimated);
        - kind "wtm": in WhatToMine's top NEW_COIN_TOP (its reference rig) and of an algo the rig
          has not measured, so no estimate for this rig ("algo" None: no supported miner)."""
        wtm = getattr(self, "wtm", None)
        if not wtm:
            return []
        known = set(self.wtm_configured)
        for key, c in self.coins.items():  # coins without a hashrate yet are configured too
            e = find_wtm_coin(wtm, key, c) if c.get("source") != "zpool" else None
            known.update(n for n, v in wtm.items() if v is e)
        rates = self.rig_algo_rates()
        r = self.ranking or {}
        price = r.get("btc_usd")
        est = []
        for name, e in wtm.items():
            rate = rates.get(str(e.get("algorithm", "")).lower())
            if name in known or not rate or e.get("lagging") or not wtm_is_coin(name, e):
                continue
            res = daily_revenue(e, rate["hs"], self.NEW_COIN_FEE_PCT)
            if res:
                res = (res[0], res[1] * (1.0 - rate.get("mfee", 0.0) / 100.0))
            if not res or res[1] <= 0:
                continue
            btc = res[1]
            if self.power_cost and price and rate["w"]:
                btc -= power_cost_btc(rate["w"], self.power_cost, price)
            est.append((btc, name, e, rate))
        values = list((r.get("revs") or {}).values()) + [x[0] for x in est]
        rows = []
        for btc, name, e, rate in sorted(est, key=lambda x: -x[0]):
            rank = 1 + sum(1 for v in values if v > btc)
            if rank <= self.NEW_COIN_TOP:
                rows.append({"kind": "rig", "rank": rank, "name": name, "e": e, "algo": rate["algo"],
                             "btc": btc, "from": rate["key"]})
        for rank, name, e, algo in wtm_top_unknown(wtm, known, self.NEW_COIN_TOP):
            if str(e.get("algorithm", "")).lower() not in rates:  # else estimated above, with your hashrate
                rows.append({"kind": "wtm", "rank": rank, "name": name, "e": e, "algo": algo})
        return rows

    def new_coin_line(self, row):
        e, algo, tag = row["e"], row["algo"], row["e"].get("tag") or row["name"]
        skipped = ""
        if str(tag).upper() in KRYPTEX_WALLET_ONLY and str(tag).upper() in (
                (getattr(self, "cfg", None) or {}).get("extra", {}).get("coins") or {}):
            skipped = ", in your config but skipped: needs your %s wallet" % str(tag).upper()
        if row["kind"] == "rig":
            return "#%d %s ~%s (%s, your %s hashrate%s)" % (
                row["rank"], tag, self.units.money(row["btc"], (self.ranking or {}).get("btc_usd")), algo,
                row["from"], skipped)
        how = "%s with %s" % (algo, pick_miner(algo, "") or pick_miner(algo)) if algo else "no supported miner"
        return "#%d %s (%s)%s" % (row["rank"], tag, how, ", data lagging" if e.get("lagging") else "")

    def announce_new_coins(self, now, price=None):
        """HiveOS message when a coin hiveswitch can mine and not in the config would be in the
        top 10 of your coins (estimated with your hashrate on its algo), or, for an algo you have
        not measured, is in WhatToMine's top 10; once per coin, again after 30 days if still there."""
        done = self.state.setdefault("new_coins_announced", {})
        for name in [n for n in done if not wtm_is_coin(n, {})]:
            del done[name]  # NiceHash prices announced by mistake (6991bbe, unreleased test build)
        rows = [r for r in self.new_coins() if r["algo"] and now - done.get(r["name"], 0) >= self.NEW_COIN_REMIND_SEC]
        if not rows:
            return
        for r in rows:
            done[r["name"]] = now
        parts = []
        for kind, what in (("rig", "would be in the top %d of your coins (estimate with your hashrate)"),
                           ("wtm", "in WhatToMine's top %d, algo not measured on your rig")):
            lines = [self.new_coin_line(r) for r in rows if r["kind"] == kind]
            if lines:
                short = ", ".join(lines[:5]) + (" and %d more (see /profit)" % (len(lines) - 5)
                                                if len(lines) > 5 else "")
                parts.append("%s: %s" % (what % self.NEW_COIN_TOP, short))
        log.info("not in your config: %s. To mine one, add it to a kryptex line or a pool line in Extra config "
                 "(and --bench it if its algo is new)", "; ".join(parts))
        if self.notify["new_coin"]:
            hive_message("info", "hiveswitch: not in your config, " + "; ".join(parts))

    def record_profit(self, now, revs, price, mining):
        """Keep the first profitability check of each hour (BTC/day of every ranked coin, BTC
        price, coin mined) for PROFIT_HIST_DAYS days, to see trends (the log restarts often)."""
        hour = int(now // 3600) * 3600
        hist = self.state.setdefault("profit_hist", [])
        if hist and hist[-1].get("t") == hour:
            return
        entry = {"t": hour, "btc": {k: round(v, 10) for k, v in revs.items()}}
        if not mining and self.state.get("current") in self.coins:
            mining = self.state["current"]  # check at startup: the miner is not running yet
        if price:
            entry["usd"] = round(price)  # BTC price, in USD or in the currency of unit=
            if self.units.fiat != "usd":
                entry["fiat"] = self.units.fiat
        if mining:
            entry["mining"] = mining
            hs = self.hashrate(mining)
            if hs:
                entry["hs"] = round(hs)
        hist.append(entry)
        cut = now - self.PROFIT_HIST_DAYS * 86400
        self.state["profit_hist"] = [e for e in hist if e.get("t", 0) >= cut]

    def history_coin(self, coin=None):
        coin = (coin or "").upper()
        if coin:
            return coin
        if self.child and self.child.alive() and self.child.coin["key"] in self.coins:
            return self.child.coin["key"]
        r = self.ranking
        return max(r["revs"].items(), key=lambda kv: kv[1])[0] if r and r.get("revs") else None

    def history_lines(self, coin, hourly=False):
        return profit_history_lines(self.state.get("profit_hist") or [], coin, hourly, self.units)

    def history_text(self, coin=None):
        coin = self.history_coin(coin)
        if not coin:
            return "No profitability data yet.\n"
        return "\n".join(self.history_lines(coin, hourly=True)) + "\n"

    def profit_text(self):
        cur = self.child.coin["key"] if self.child and self.child.alive() else None
        r = self.ranking
        if not r:
            return "hiveswitch %s: no profitability check yet (one every %d min)\n" % (VERSION, self.EVAL_SEC // 60)
        head = "hiveswitch %s - mining %s - checked %s" % (VERSION, cur or "nothing",
                                                          time.strftime("%H:%M", time.localtime(r["t"])))
        if r.get("btc_usd"):
            head += " - BTC %.0f%s" % (r["btc_usd"], FIATS[self.units.fiat])
        notes = ["Pool fees and rejected shares deducted, dev fee (%g %%) not deducted." % DEV_FEE_PCT]
        if self.power_cost:
            notes.append("Electricity deducted: GPU draw (nvidia-smi) at %g %s/kWh; ~ = not measured yet, "
                         "average of the other coins." % (self.power_cost, FIATS[self.units.fiat].strip()))
        else:
            notes.append("Electricity not deducted (set 'option power_cost=0.15' in Extra config, in %s/kWh)."
                         % FIATS[self.units.fiat].strip())
        hist = []
        coin = self.history_coin()
        if coin and self.state.get("profit_hist"):
            hist = [""] + self.history_lines(coin) + ["Every hour: --history %s (or /history?coin=%s)" % (coin, coin)]
        new = self.new_coins()
        rig = [r for r in new if r["kind"] == "rig"]
        ref = [r for r in new if r["kind"] == "wtm"]
        if rig:
            hist += ["", "Not in your config, would be in the top %d of your coins (estimated with your hashrate "
                     "on the same algo, %g %% pool fee):" % (self.NEW_COIN_TOP, self.NEW_COIN_FEE_PCT)]
            hist += ["  " + self.new_coin_line(r) for r in rig]
        if ref:
            hist += ["", "WhatToMine top %d (its reference rig), not in your config, algo not measured on your rig:"
                     % self.NEW_COIN_TOP]
            hist += ["  " + self.new_coin_line(r) for r in ref]
        return "\n".join([head] + ranking_lines(r, cur, self.units) + notes + hist) + "\n"

    def sample(self):
        if not self.child or self.tune or time.time() - self.child.started < self.WARMUP_SEC:
            return
        khs, st = self.child.stats()
        if khs <= 0:
            return
        key = self.child.coin["key"]
        if key not in self.coins:
            return
        m = self.state["measured"].get(key)
        if not m or not self.measure_ok(m, key):
            m = self.state["measured"][key] = {"hs": khs * 1000.0, "n": 0, "oc": self.oc_sig(key),
                                               "miner": self.coins[key].get("miner")}
        m["hs"] = m["hs"] * 0.95 + khs * 1000.0 * 0.05
        m["n"] += 1
        m["t"] = time.time()
        ar = st.get("ar") if isinstance(st, dict) else None
        try:
            acc, rej = int(ar[0]), int(ar[1])
        except (TypeError, ValueError, IndexError, KeyError):
            acc = rej = None
        if acc is not None:
            last, self.share_mark = self.share_mark, (self.child, acc, rej)
            if last and last[0] is self.child and acc >= last[1] and rej >= last[2]:
                add_shares(m, acc - last[1], rej - last[2])
        w = gpu_power()
        if w:
            m["w"] = round(w if not m.get("w") else m["w"] * 0.9 + w * 0.1, 1)

    def check_child(self):
        if self.child and not self.child.alive():
            code = self.child.proc.returncode
            key = self.child.coin["key"]
            now = time.time()
            self.crashes = [t for t in self.crashes if now - t < 600] + [now]
            log.error("%s exited with code %s (%d crash(es) in 10 min)", self.child.coin["miner"], code,
                      len(self.crashes))
            # a GPU error (Xid) made the miner exit (forge on PRL: Xid 109, CUDA error 719, exit code 1)
            if self.oc_current == "tuned" and self.check_tuned_errors(exited=True):
                self.crashes.pop()  # not the pool's fault
                return  # tuned OC one step back, miner restarted
            gpu = self.check_gpu_errors(key, "the miner exited with code %s" % code)
            if gpu:  # not the pool's fault: does not count toward a pool failover
                self.crashes.pop()
                self.gpu_crashes = [t for t in getattr(self, "gpu_crashes", []) if now - t < 600] + [now]
            if len(self.crashes) >= 5 or len(getattr(self, "gpu_crashes", [])) >= 5:
                hive_message("danger", "hiveswitch: %s keeps crashing" % self.child.coin["miner"])
                time.sleep(60)
            if len(self.crashes) >= 3 and key in self.coins and len(self.coins[key]["urls"]) > 1:
                self.crashes = []
                return self.failover(key, "miner exited 3 times in 10 min", time.time())
            # a GPU error is not the pool's fault: restart on the same pool
            self.start(key, "GPU error" if gpu else "exit code %s" % code, record=False)

    # -- pool failover ---------------------------------------------------- #
    def failover(self, key, reason, now):
        urls = self.coins[key]["urls"]
        old = self.url_idx.get(key, 0) % len(urls)
        new = (old + 1) % len(urls)
        self.pool_fails += 1
        if new != 0:
            self.backup_since = self.backup_since or now
        else:
            self.backup_since = None
        if len(urls) == 1:
            log.warning("pool %s: %s, restarting the miner (no backup pool)", urls[0], reason)
        else:
            log.warning("pool %s: %s, switching to %s", urls[old], reason, urls[new])
        if self.pool_fails == len(urls):
            hive_message("danger", "hiveswitch: %s: no pool works (%s)" % (key, reason))
        elif len(urls) > 1:
            hive_message("warning", "hiveswitch: pool %s down, using %s" % (urls[old], urls[new]))
        self.url_idx[key] = new
        self.start(key, "pool failover", record=False)

    def hive_oc_mtime(self):
        try:
            return os.path.getmtime(NVIDIA_OC_CONF)
        except OSError:
            return None

    def check_hive_oc(self):
        """HiveOS applies its OC at once when the user changes it, over the OC hiveswitch set.
        Put back the Extra config OC of the running coin when that happens."""
        mtime = self.hive_oc_mtime()
        last, self.hive_oc_seen = getattr(self, "hive_oc_seen", mtime), mtime
        if mtime == last or not self.child or not self.child.alive():
            return
        if self.oc_current == "hive":
            log.info("HiveOS applied a new flight sheet OC (used for %s)", self.child.coin["key"])
            return
        log.warning("HiveOS applied its flight sheet OC while %s runs with the Extra config OC: "
                    "applying the Extra config OC again (change the OC there, or keep both the same)",
                    self.child.coin["key"])
        self.oc_current = None
        self.set_oc(self.child.coin)

    GPU_MSG_SEC = 300  # at most one HiveOS message about GPU errors in this time

    def check_gpu_errors(self, key, why="no hashrate"):
        """No hashrate, or the miner exited: True if the NVIDIA driver reported a new GPU error (Xid),
        after telling the user (log, and HiveOS message: HiveOS itself says nothing about Xids). The
        miner process keeps a broken CUDA context, so the caller restarts it on the same pool (KRig on
        3080: back to full hashrate without a reboot)."""
        new = [x for x in gpu_xids() if x[0] > self.xid_mark]
        if not new:
            return False
        self.xid_mark = max(x[0] for x in new)
        buses = gpu_buses()
        what = xid_text(new, buses)
        idx = {b: i for i, b in enumerate(buses)}
        gpus = sorted({idx[xid_bus(p)] for _, p, _ in xid_culprits(new) if xid_bus(p) in idx})
        on = " on " + ", ".join("GPU%d" % i for i in gpus) if gpus else ""
        lower = "the OC of %s" % ", ".join("GPU%d" % i for i in gpus) if gpus else "the OC of this algo"
        log.error("GPU error%s while mining %s (%s): %s, restarting it on the same pool. "
                  "Lower %s; reboot the rig if the hashrate does not come back", on, key, what, why, lower)
        now = time.time()
        if now - getattr(self, "gpu_msg_at", 0) >= self.GPU_MSG_SEC:
            self.gpu_msg_at = now
            hive_message("danger", "hiveswitch: GPU error%s while mining %s (%s), %s, miner restarted. "
                         "Lower %s; reboot if it does not recover" % (on, key, what, why, lower))
        return True

    def check_pool(self, now):
        """Detect a dead pool (no hashrate, or no accepted share) and fail over / fail back."""
        if not self.child or not self.child.alive() or not self.health:
            return
        key = self.child.coin["key"]
        if key not in self.coins:
            return
        urls = self.coins[key]["urls"]
        h = self.health
        khs, st = self.child.stats()
        if khs > 0:
            h["ok"] = now
            h.setdefault("hashing_since", now)
            if now - h["hashing_since"] > 600 and not h["shares"]:
                h["shares"] = None  # miner without share counters: 10 min of hashrate counts as healthy
                self.pool_fails = 0
        else:
            h.pop("hashing_since", None)
            if now - h["ok"] > 60 and self.check_gpu_errors(key):
                # not the pool's fault: restart on the same pool, no failover
                return self.start(key, "GPU error", record=False)
        ar = st.get("ar") if isinstance(st, dict) else None
        acc = ar[0] if isinstance(ar, list) and ar and isinstance(ar[0], (int, float)) else None
        if acc is not None:
            if h["acc"] is not None and acc > h["acc"]:
                h["acc_t"], h["shares"] = now, True
                if self.pool_fails:
                    log.info("pool %s: shares accepted, pool OK", self.child.coin["url"])
                self.pool_fails = 0
                if self.url_idx.get(key, 0) % len(urls) == 0:
                    self.failback_delay = self.FAILBACK_SEC
            if h["acc"] is None or acc != h["acc"]:
                h["acc"] = acc
        down = self.POOL_DOWN_SEC if self.pool_fails < len(urls) else 600
        if now - h["ok"] > down:
            return self.failover(key, "no hashrate for %d min" % (down // 60), now)
        if h["shares"] and now - h["acc_t"] > self.SHARES_STALL_SEC:
            return self.failover(key, "no accepted share for %d min" % (self.SHARES_STALL_SEC // 60), now)
        if (self.url_idx.get(key, 0) % len(urls) and self.backup_since
                and now - self.backup_since > self.failback_delay):
            log.info("trying the main pool %s again (on backup for %d min)", urls[0],
                     (now - self.backup_since) // 60)
            self.failback_delay = min(self.failback_delay * 2, 4 * 3600)
            self.url_idx[key] = 0
            self.backup_since = None
            self.pool_fails = 0
            self.start(key, "back to main pool", record=False)

    # -- benchmark -------------------------------------------------------- #
    def check_gpus(self):
        """Forget measured hashrates when the GPUs or the driver changed."""
        sig = gpu_signature()
        if not sig:
            return
        old = self.state.get("gpu_signature")
        if old and old != sig:
            cur, prev = sig.split(";"), old.split(";")
            if len(cur) < len(prev) and all(g in prev for g in cur):
                # a GPU missing (hung, fell off the bus): not a hardware change, keep everything
                log.warning("%d GPU(s) seen instead of %d: measured hashrates kept (reboot the rig if a GPU hung)",
                            len(cur), len(prev))
                return
            log.warning("GPUs or driver changed, measured hashrates reset (benchmarks will run again)")
            self.state["measured"] = {}
            self.state.pop("bench_failed", None)
            self.state.pop("tuned_oc", None)  # tuned for the old GPUs
            self.state.pop("autotune", None)
            self.state.pop("card_hints", None)
        self.state["gpu_signature"] = sig

    def bench_pool(self, key):
        c = self.coins.get(key) or {}
        return "%s %s" % (c.get("url"), c.get("user"))

    def bench_failures(self, key):
        """(count, last time) of the failed benchmarks of a coin in a row, on its current pool and
        wallet (a failure on another pool or wallet, e.g. a refused login, does not count)."""
        f = (self.state.get("bench_failed") or {}).get(key)
        if f is None:
            return 0, 0
        if isinstance(f, dict):
            if f.get("pool") and f["pool"] != self.bench_pool(key):
                return 0, 0
            return f.get("n", 1), f.get("t", 0)
        return 1, f  # older versions: time of the last failure

    def autobanned(self, key):
        """Too many failed benchmarks in a row (or one a retry cannot fix): the coin is neither mined
        nor benchmarked automatically until a manual --bench succeeds (or its pool or wallet changes)."""
        return self.bench_failures(key)[0] >= self.BENCH_MAX_FAILS

    def bench_info(self, key, now, current=None):
        """(needed, reason) for the automatic benchmark of a coin, in the autobench mode."""
        if key == current:
            return False, "realtime measuring"
        m = self.state["measured"].get(key) or {}
        why = None
        if not m:
            why = "never measured"
        elif not self.oc_matches(m.get("oc"), key):
            why = "measured with another OC"
        elif not self.measure_ok(m, key):
            why = "measured with another miner (%s)" % m.get("miner")
        elif "bench" in m and m.get("bv", 1) < self.BENCH_VERSION and m.get("n", 0) <= self.MIN_SAMPLES:
            why = "benchmarked by an older version"
        elif m.get("n", 0) < self.MIN_SAMPLES:
            why = "not enough measurements"
        refresh = self.BENCH_REFRESH_SEC.get(self.autobench)
        if why is None:
            age = now - m.get("t", now)
            if not refresh:
                return False, "measured %s ago" % fmt_age(age)
            if age < refresh:
                return False, "measured %s ago, again in %s" % (fmt_age(age), fmt_age(refresh - age))
            if self.autobench == "on":
                r = self.ranking
                if not r or not r.get("revs"):
                    return False, "measured %s ago, waiting for a profitability check" % fmt_age(age)
                top = max(r["revs"].values())
                v = r["revs"].get(key)
                if v is None or top <= 0:
                    return False, "measured %s ago, no profitability data" % fmt_age(age)
                if v < top * self.BENCH_RELEVANT:
                    return False, "measured %s ago, not needed (%+.0f %% vs top)" % (fmt_age(age), (v / top - 1) * 100)
            why = "measured %s ago" % fmt_age(age)
        n, t = self.bench_failures(key)
        if n >= self.BENCH_MAX_FAILS:
            f = (self.state.get("bench_failed") or {}).get(key) or {}
            if f.get("why") and MINER_ERROR_PERMANENT_RE.search(f["why"]):
                return False, "autobanned, the miner said: %s (--bench %s to try again)" % (f["why"], key)
            said = "; last error: %s" % f["why"] if f.get("why") else ""
            return False, "autobanned after %d failed benchmarks%s (--bench %s to try again)" % (n, said, key)
        if self.autobench == "off":
            failed = "; benchmark failed %d time%s, last %s ago" % (n, "s" if n > 1 else "", fmt_age(now - t)) if n else ""
            return False, "%s%s (autobench off: --bench %s)" % (why, failed, key)
        if n and now - t < self.BENCH_RETRY_SEC:
            return False, "%s; benchmark failed, retry in %s" % (why, fmt_age(self.BENCH_RETRY_SEC - (now - t)))
        return True, why

    def bench_needed(self, now, current=None):
        """Coin to benchmark next (other than the current one, measured while it runs), or None."""
        for key in self.coins:
            if self.bench_info(key, now, current)[0]:
                return key
        return None

    def bench_status_text(self):
        now = time.time()
        cur = self.child.coin["key"] if self.child and self.child.alive() else None
        out = ["autobench %s: %s" % (self.autobench, AUTOBENCH_MODES[self.autobench])]
        if self.bench:
            out.append("Benchmark running: %s" % self.bench["key"])
        if self.bench_queue:
            out.append("Queued: %s" % ", ".join(self.bench_queue))
        out.append("")
        r = self.ranking or {}
        revs, price = r.get("revs") or {}, r.get("btc_usd")
        # by profit, highest first; coins without a profit (not measured, no data) after them
        keys = sorted(self.coins, key=lambda k: (k not in revs, -revs.get(k, 0)))
        width = max([len(k) for k in list(self.coins) + list(self.banned)] + [4])
        fmt = "%-*s  %-12s  %-12s  %-14s  %-12s  %-10s  %s"

        def oc_text(key, c):
            """Which OC the coin gets: its coin line, its algo's oc line, the flight sheet's, or none."""
            label = self.oc_for(dict(c, key=key))[0]
            return {key: "coin", "hive": "flight sheet", "stock": "none", "tuned": "tuned"}.get(label, "algo")

        def row(key, c, profit, nxt):
            m = self.state["measured"].get(key) or {}
            hs = m.get("hs") if m.get("n", 0) >= self.MIN_SAMPLES else None
            last = fmt_age(now - m["bench"]) + " ago" if m.get("bench") else "-"
            return fmt % (width, key, c.get("algo") or "?", oc_text(key, c), fmt_hashrate(hs) if hs else "-",
                          profit, last, nxt)

        out.append(fmt % (width, "coin", "algo", "oc", "hashrate", "profit", "last bench", "next benchmark"))
        for key in keys:
            needed, why = self.bench_info(key, now, cur)
            profit = self.units.money(revs[key], price, short=True) if key in revs else "-"
            out.append(row(key, self.coins[key], profit, "%s%s%s" % (
                "due: " if needed else "", why, "  <- mining" if key == cur else "")))
        for key in sorted(self.banned):
            out.append(row(key, self.banned[key], "-", "banned (option ban)"))
        return "\n".join(out) + "\n"

    def bench_failed(self, key, now, detail=None):
        """Count a failed benchmark. detail: the miner's error line; one a retry cannot fix (not
        enough GPU memory) stops the automatic retries at once. Returns the failures in a row."""
        n = self.bench_failures(key)[0] + 1
        if detail and MINER_ERROR_PERMANENT_RE.search(detail):
            n = max(n, self.BENCH_MAX_FAILS)
        f = self.state.setdefault("bench_failed", {})[key] = {"n": n, "t": now, "pool": self.bench_pool(key)}
        if detail:
            f["why"] = detail
        return n

    def request_bench(self, key=None):
        """Queue benchmarks from the local API: one coin, or every coin. Returns the queued keys."""
        keys = [key.upper()] if key else list(self.coins)
        unknown = [k for k in keys if k not in self.coins]
        if unknown:
            raise HiveSwitchError("unknown coin %s (coins: %s)" % (", ".join(unknown), ", ".join(self.coins)))
        for k in keys:
            if k not in self.bench_queue:
                self.bench_queue.append(k)
        log.info("benchmark requested: %s", ", ".join(keys))
        return list(self.bench_queue)

    AUTOTUNE_AFTER_SEC = 600  # autotune: not before the coin mined has run this long
    AUTOTUNE_NEAR = 0.7       # autotune: coins earning at least 70 % of the top one, best first

    def tune_score(self, key):
        """(score(hashrate H/s, watts), priced) for the eco tuning: profit after electricity
        (BTC/day) when 'option power_cost' and the coin's profit are known (priced True), else
        hashrate per watt."""
        r = getattr(self, "ranking", None) or {}
        rev, price = (r.get("revs") or {}).get(key), r.get("btc_usd")
        if getattr(self, "power_cost", 0) and rev and price and key in self.coins and self.hashrate(key):
            hs0 = self.hashrate(key)
            gross = rev + ((r.get("detail") or {}).get(key) or {}).get("power_btc", 0)
            per_hs, per_w = gross / hs0, power_cost_btc(1, self.power_cost, price)
            return (lambda h, w: h * per_hs - w * per_w), True
        return (lambda h, w: h / w), False

    def eco_score(self, key):
        return self.tune_score(key)[0]

    def tune_goal(self, goal="auto"):
        """auto: the profit after electricity when its price is set (option power_cost), else the
        hashrate."""
        if goal in ("perf", "eco"):
            return goal
        if self.autotune in ("perf", "eco") and goal == "option":
            return self.autotune
        return "eco" if getattr(self, "power_cost", 0) else "perf"

    def without_oc(self, key):
        """True when the coin runs with no OC at all: no coin or oc line, no tuned OC, and no
        flight sheet OC for its algo (or one with every clock at 0)."""
        label = self.oc_for(self.coins[key])[0]
        if label == "stock":
            return True
        if label == "hive":
            hive = self.hive_oc() or {}
            return not any(v != "0" for f, v in hive.items() if f != "pl")
        return False

    def card_hints(self):
        """What earlier automatic tunings learned about these GPUs (reset with the GPUs)."""
        return dict(self.state.get("card_hints") or {})

    def save_card_hints(self, t):
        """Keep, per GPU, the highest temperature seen and the lowest memory offset that failed."""
        tu, n = t["tuner"], len(t["buses"])
        h = self.state.setdefault("card_hints", {})
        temps = list(h.get("temp_max") or []) + [None] * n
        for st in t["steps"]:
            for i, v in enumerate((st.get("temp") or [])[:n]):
                if v is not None and (temps[i] is None or v > temps[i]):
                    temps[i] = v
        h["temp_max"] = temps[:n]
        found = tu.hints_found() if t.get("what") == "auto" and hasattr(tu, "hints_found") else {}
        fatal = t.get("fatal") or {}
        if fatal.get("field") in TUNE_FATAL_FIELDS:
            found[fatal["field"] + "_fatal"] = [fatal["gpus"].get(i) for i in range(n)]
        for key in ["mem_offset_fail", "core_offset_fail"] + [f + "_fatal" for f in TUNE_FATAL_FIELDS]:
            if key not in found and key not in h:
                continue
            vals = list(h.get(key) or []) + [None] * n
            for i, v in enumerate((found.get(key) or [])[:n]):
                if v is not None and (vals[i] is None or v < vals[i]):
                    vals[i] = v
            h[key] = vals[:n]

    def autotune_candidate(self):
        """The coin to tune next: earning at least AUTOTUNE_NEAR of the top coin, best first, its
        algo not tried yet, running with no OC."""
        revs = ((getattr(self, "ranking", None) or {}).get("revs")) or {}
        if not revs:
            return None
        top = max(revs.values())
        if top <= 0:
            return None
        tried = self.state.get("autotune") or {}
        for key in sorted(revs, key=lambda k: -revs[k]):
            if revs[key] < top * self.AUTOTUNE_NEAR:
                break
            if key not in self.coins or self.autobanned(key):
                continue
            algo = (self.coins[key].get("algo") or "").lower()
            if algo and algo not in tried and self.without_oc(key):
                return key
        return None

    def maybe_autotune(self, now):
        """option autotune=on: tune, once per algo, the coins close to the top (AUTOTUNE_NEAR)
        that run without any OC (no oc line, no flight sheet OC for their algo), best first."""
        if self.autotune == "off" or self.bench or self.tune or self.tune_request or self.force:
            return
        if not self.child or not self.child.alive() or now - self.child.started < self.AUTOTUNE_AFTER_SEC:
            return
        if not has_nvidia():
            return
        key = self.autotune_candidate()
        if not key:
            return
        algo = (self.coins[key].get("algo") or "").lower()
        goal = self.tune_goal("option")
        self.state.setdefault("autotune", {})[algo] = {"t": now, "goal": goal, "coin": key}
        save_json(self.state_path, self.state)
        try:
            note = self.request_tune(key, None, "auto", goal=goal)
            log.info("autotune: %s", note)
        except HiveSwitchError as e:
            log.warning("autotune %s: %s", key, e)

    def maybe_bench(self, now):
        if not self.child or not self.child.alive() or self.child.coin["key"] not in self.coins:
            return
        if self.bench_queue:  # asked from the shell: no waiting
            return self.start_bench(self.bench_queue.pop(0), now)
        if (self.autobench == "off" or self.force or len(self.coins) < 2
                or now - self.child.started < self.BENCH_AFTER_SEC or now < self.bench_retry_at):
            return
        key = self.bench_needed(now, self.child.coin["key"])
        if key:
            self.start_bench(key, now)

    def start_bench(self, key, now):
        job = self.job(key)
        try:
            ensure_miner(job["miner"])
        except Exception as e:
            log.warning("benchmark %s: cannot prepare %s (%s)", key, job["miner"], e)
            self.bench_failed(key, now)
            return
        if not pool_reachable(job["url"]):  # network down: not a failure of the coin, keep mining
            log.warning("benchmark %s: pool %s unreachable (network down?), retrying in 1 h", key, job["url"])
            self.bench_retry_at = now + 3600
            return
        log.info("benchmark %s (%s): mining it about %d min on your pool %s to measure the hashrate",
                 key, job["algo"], (self.BENCH_WARMUP_MIN_SEC + self.BENCH_MEASURE_SEC) // 60 + 1, job["url"])
        hive_message("info", "hiveswitch: benchmark %s (%s) for about 5 min, then back to %s"
                     % (key, job["algo"], self.child.coin["key"]))
        self.bench = {"key": key, "back": self.child.coin["key"], "started": now, "hashing": None, "samples": [],
                      "logged": False, "url": job["url"]}
        self.launch(job)

    def tick_bench(self, now):
        b = self.bench
        if not self.child.alive():
            return self.end_bench(None, "the miner quit by itself (exit code %s) after %d s, %s" % (
                self.child.proc.returncode, now - b["started"],
                "before hashing" if b["hashing"] is None else "while measuring"))
        khs, _ = self.child.stats()
        if b["hashing"] is None:
            if khs > 0:
                b["hashing"] = now
            elif now - b["started"] > self.BENCH_NO_HASH_SEC:
                return self.end_bench(None, "no hashrate after %d min" % (self.BENCH_NO_HASH_SEC // 60))
            return
        if b.get("measuring") is None:
            b.setdefault("warm", []).append((now, khs))
            warm = now - b["hashing"]
            recent = [v for t, v in b["warm"] if t >= now - self.BENCH_STABLE_SEC]
            stable = (warm >= self.BENCH_WARMUP_MIN_SEC and warm >= self.BENCH_STABLE_SEC and recent
                      and min(recent) > 0
                      and (max(recent) - min(recent)) / median(recent) * 100 <= self.BENCH_STABLE_PCT)
            if stable or warm >= self.BENCH_WARMUP_MAX_SEC:
                b["measuring"] = now
                b["warmup"] = round(warm)
                log.info("benchmark %s: hashrate %s after %d s, measuring %d s", b["key"],
                         "stable" if stable else "still moving", warm, self.BENCH_MEASURE_SEC)
            return
        if khs > 0:
            b["samples"].append(khs * 1000.0)
            w = gpu_power()
            if w:
                b.setdefault("watts", []).append(w)
            if not b["logged"] and now - b["measuring"] >= 60:
                b["logged"] = True
                raw = self.child.raw_stats()
                log.info("benchmark %s: miner API sample: %s", b["key"], json.dumps(raw)[:3000] if raw else None)
        if now - b["measuring"] >= self.BENCH_MEASURE_SEC:
            if len(b["samples"]) < 5:
                return self.end_bench(None, "hashrate too unstable")
            return self.end_bench(median(b["samples"]), None)

    def end_bench(self, hs, error):
        b, self.bench = self.bench, None
        key, now = b["key"], time.time()
        if hs:
            old = self.state["measured"].get(key) or {}
            m = self.state["measured"][key] = {"hs": hs, "n": self.MIN_SAMPLES, "t": now, "bench": now,
                                               "bv": self.BENCH_VERSION, "oc": self.oc_sig(key),
                                               "warmup": b.get("warmup"), "miner": self.coins[key].get("miner")}
            if b.get("watts"):
                m["w"] = round(median(b["watts"]), 1)
            if old.get("oc") == m["oc"] and old.get("miner") == m["miner"]:  # keep the shares counted
                for f in ("acc", "rej"):
                    if f in old:
                        m[f] = old[f]
            (self.state.get("bench_failed") or {}).pop(key, None)
            log.info("benchmark %s: %s", key, fmt_hashrate(hs))
            # HiveOS message with the profit at the next check (right after: last_eval = 0 below)
            pending = self.state.setdefault("bench_notify", [])
            if key not in pending:
                pending.append(key)
        elif not pool_reachable(b.get("url", "")):  # the network, not the coin: not counted as a failure
            log.warning("benchmark %s failed: %s, pool unreachable (network down?), retrying in 1 h", key, error)
            self.bench_retry_at = now + 3600
        else:
            line = getattr(self.child, "error_line", lambda: None)() if self.child else None
            if line:
                error = "%s; the miner said: %s" % (error, line)
            n = self.bench_failed(key, now, line)
            if line and MINER_ERROR_PERMANENT_RE.search(line):
                retry = "not enough GPU memory: autobanned, not mined nor benchmarked (--bench %s to try again)" % key
            elif n >= self.BENCH_MAX_FAILS:
                retry = "%d failures in a row: autobanned, not mined nor benchmarked (--bench %s to try again)" % (n, key)
            else:
                retry = "retrying in 24 h" if self.autobench != "off" else "--bench %s to try again" % key
            log.warning("benchmark %s failed: %s (%s)", key, error, retry)
            hive_message("warning", "hiveswitch: benchmark %s failed: %s%s" % (
                key, error, "; autobanned (--bench %s to try again)" % key if n >= self.BENCH_MAX_FAILS else ""))
        save_json(self.state_path, self.state)
        self.last_eval = 0  # re-evaluate profitability with the new data
        self.start(b["back"], "after benchmark", record=False)

    # -- OC tuning -------------------------------------------------------- #
    def request_tune(self, key, pl, what="core", step=None, minutes=None, validate=None, keep=None, goal="auto",
                     start="oc"):
        """Queue an OC tuning of a coin's algo, from the local API. The power limit is required:
        tuning never goes above it. step: MHz per step (default 15 on the core); minutes: measure
        time per step (default 3, plus 1 min to settle); validate: minutes of the final run
        (default 30); keep: GPU indexes (e.g. "0" or "0,2") left at their starting value.
        Returns a short description."""
        key = (key or "").upper()
        if key not in self.coins:
            raise HiveSwitchError("tune: unknown coin %r (coins: %s)" % (key, ", ".join(self.coins)))
        if what not in ("core", "mem", "auto"):
            raise HiveSwitchError("tune: what=%r, expected auto, core or mem" % what)
        if goal not in ("auto", "perf", "eco"):
            raise HiveSwitchError("tune: goal=%r, expected auto, perf or eco" % goal)
        goal = self.tune_goal(goal)
        if start not in ("oc", "stock"):
            raise HiveSwitchError("tune: start=%r, expected oc or stock" % start)
        if what == "auto" and pl in (None, ""):
            pl = None  # the OC's own power limit, else the GPUs' default one (begin_tune)
        else:
            try:
                pl = int(pl)
            except (TypeError, ValueError):
                raise HiveSwitchError("tune: give the power limit in W, e.g. pl=280 (it is never exceeded)")
            if not 100 <= pl <= 500:
                raise HiveSwitchError("tune: pl=%d W is out of range (100-500)" % pl)
        def number(name, v, lo, hi, default):
            if v in (None, ""):
                return default
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise HiveSwitchError("tune: %s=%r is not a whole number" % (name, v))
            if not lo <= v <= hi:
                raise HiveSwitchError("tune: %s=%d is out of range (%d-%d)" % (name, v, lo, hi))
            return v
        step = number("step", step, 1, 500, None)
        if what == "core" and step and step % 15:
            # NVIDIA core clocks move by 15 MHz bins (a 3080 locked at 1880 runs at 1875): a smaller or
            # odd step would measure the same clock twice and stop as "no gain".
            raise HiveSwitchError("tune: step=%d, the core clock moves by 15 MHz: use 15, 30, 45..." % step)
        minutes = number("minutes", minutes, 1, 60, self.TUNE_MEASURE_SEC // 60)
        validate = number("validate", validate, 5, 240, self.TUNE_VALIDATE_SEC // 60)
        kept = []
        for x in str(keep or "").replace(" ", ",").split(","):
            if x.strip():
                kept.append(number("keep", x.strip(), 0, 31, None))
        kept = sorted(set(kept))
        if self.tune or self.tune_request:
            raise HiveSwitchError("tune: already running (stop it with /tune?stop=1)")
        self.tune_request = {"key": key, "pl": pl, "what": what, "step": step, "minutes": minutes,
                             "validate": validate, "keep": kept, "goal": goal, "start": start}
        return ("OC tuning of %s (%s, %s%s%s) queued: %s, %s%d min per step, %d min validation%s"
                % (key, self.coins[key]["algo"], what, " " + goal if what == "auto" else "",
                   ", from stock clocks" if start == "stock" else "",
                   "pl %d W" % pl if pl else "pl of the OC, else the GPUs' default one",
                   "" if what == "auto" else "step %s MHz, " % (step or "default"), minutes, validate,
                   ", GPU %s kept" % ",".join(map(str, kept)) if kept else ""))

    def stop_tune(self):
        self.tune_request = None
        if self.tune:
            self.tune["stop"] = True
            return "stopping: the OC of your config is put back"
        return "no tuning running"

    def tune_record(self, now=None, t=None):
        """Report data of a tuning (same shape as the saved state["tune"])."""
        t = t or self.tune
        tu = t["tuner"]
        now = now or time.time()
        return {"coin": t["key"], "algo": t["algo"], "started": t["started"], "t": now,
                "minutes": round((now - t["started"]) / 60), "pl": tu.base.get("pl"), "field": tu.field,
                "step": tu.step, "step_minutes": t["measure_sec"] // 60, "validate_minutes": t["validate_sec"] // 60,
                "buses": t["buses"], "start": tu.start, "final": list(tu.good), "first_hs": tu.first,
                "best_hs": tu.best, "states": list(tu.state), "why": list(tu.why), "steps": t["steps"],
                "phase": tu.phase, "what": t.get("what"), "goal": t.get("goal"),
                "stage": getattr(tu, "stage_name", None), "profile": getattr(tu, "profile", None),
                "stages": [[n, lines] for n, lines in getattr(tu, "stages", [])]}

    def tune_status(self):
        if not self.tune:
            return {"running": False, "queued": self.tune_request, "last": self.state.get("tune")}
        return dict(self.tune_record(), running=True)

    def tune_report_text(self, last=None):
        if self.tune:
            return tune_report(self.tune_status(), last)
        text = tune_report(self.state.get("tune"), last)
        if self.tune_request:
            text = "Queued: %s\n\n" % self.tune_request + text
        return text

    def begin_tune(self, now):
        req, self.tune_request = self.tune_request, None
        key = req["key"]
        job = self.job(key)
        try:
            label, oc = self.oc_for(job)
            if req.get("start") == "stock":  # as if never tuned: no offset, no lock
                label, oc = "stock", {}
            if oc is None:
                base = self.hive_oc()
                if base is None:
                    raise HiveSwitchError("cannot read the HiveOS OC %s" % NVIDIA_OC_CONF)
            else:
                base = {} if label == "stock" else oc
            base = dict(normalize_oc(base))
            if req["pl"]:
                base["pl"] = str(req["pl"])
            elif base["pl"] == "0":  # auto, no power limit in the OC: the GPUs' default one
                default = gpu_default_pl()
                if not default:
                    raise HiveSwitchError("no power limit in the OC and nvidia-smi gives no default one: give pl=")
                base["pl"] = " ".join(map(str, default))
            req["pl"] = base["pl"]
            buses = gpu_buses()
            if not buses:
                raise HiveSwitchError("nvidia-smi gives no GPU")
            keep = req.get("keep") or []
            if any(i >= len(buses) for i in keep):
                raise HiveSwitchError("keep=%s: this rig has GPU 0 to %d" % (",".join(map(str, keep)), len(buses) - 1))
            if req["what"] == "auto":
                score, priced = self.tune_score(key)
                tuner = AutoTuner(base, len(buses), req.get("goal") or "perf", keep=keep, eco_score=score,
                                  priced=priced, hints=self.card_hints(), core_max=gpu_core_max(),
                                  mem_locks=gpu_mem_locks())
            else:
                tuner = OcTuner(base, len(buses), req["what"], step=req.get("step"), keep=keep)
            binary = ensure_miner(job["miner"])
        except Exception as e:
            log.warning("OC tune %s: cannot start (%s)", key, e)
            self.state["tune"] = {"coin": key, "t": now, "error": str(e)}
            return
        back = self.child.coin["key"] if self.child and self.child.coin["key"] in self.coins else key
        self.tune = {"key": key, "job": job, "binary": binary, "back": back, "tuner": tuner, "buses": buses,
                     "started": now, "xids": 0, "algo": job.get("algo") or key, "stop": False, "steps": [],
                     "what": req["what"], "goal": req.get("goal") if req["what"] == "auto" else None,
                     "measure_sec": req.get("minutes", self.TUNE_MEASURE_SEC // 60) * 60,
                     "validate_sec": req.get("validate", self.TUNE_VALIDATE_SEC // 60) * 60}
        log.info("OC tune %s (%s): %s, pl %s W fixed; about %d min per step, then a "
                 "%d min validation. Stop it with: hs --tune-stop", key, job.get("algo"),
                 "automatic" if req["what"] == "auto" else "%s from %s, step %d" % (
                     tuner.field, " ".join(map(str, tuner.start)), tuner.step), req["pl"],
                 (self.TUNE_SETTLE_SEC + self.tune["measure_sec"]) // 60, self.tune["validate_sec"] // 60)
        if req["what"] == "auto":
            log.info("OC tune %s: automatic (%s): first a probe of what the algo needs (3 steps), then "
                     "the clocks that matter, then a validation", key, req.get("goal") or "perf")
        hive_message("info", "hiveswitch: OC tuning of %s started (pl %s W)" % (key, req["pl"]))
        self.tune_apply(now, restart=not (self.child and self.child.alive() and self.child.coin["key"] == key))

    def tune_apply(self, now, restart):
        t = self.tune
        oc = t["tuner"].oc()
        with self.lock:
            if restart and self.child:
                self.child.stop()
            apply_oc(oc, "tune %s" % t["tuner"].phase)
            self.oc_current = "tune"
            if restart or not self.child or not self.child.alive():
                self.child = Child(t["job"], t["binary"], CHILD_API_PORT)
        n = len(t["buses"])
        t["round"] = {"started": now, "hashing": None, "samples": [[] for _ in range(n)], "zero": [0] * n,
                      "rej": None, "acc": None, "restarted": restart, "w": [[] for _ in range(n)], "temp": [[] for _ in range(n)],
                      "mhz": [[] for _ in range(n)], "checked": False, "relocked": [],
                      "pcap": [[] for _ in range(n)], "memutil": [[] for _ in range(n)]}
        self.tune_check_locks("applied")

    def tune_check_locks(self, when):
        """Read back the locked clocks (nvtool) and apply the step again on a GPU that does not have
        the value set: a lock that does not hold would make the step measure another clock.
        Returns the locks read, [] when not a locked clock or not readable."""
        t = self.tune
        tu = t["tuner"]
        col = {"core_lock": 0, "mem_lock": 1}.get(tu.field)
        if col is None:
            return []
        want = tu.cur
        locks = [x[col] for x in gpu_locks()[:len(want)]]
        wrong = [i for i, v in enumerate(locks) if v is not None and v != want[i]]
        if wrong:
            log.warning("OC tune: %s lock %s, %s expected (%s); applying it again", tu.field,
                        " ".join("GPU%d %s" % (i, locks[i]) for i in wrong),
                        " ".join(str(want[i]) for i in wrong), when)
            with self.lock:
                apply_oc(tu.oc(), "tune %s again" % tu.phase)
            t["round"]["relocked"] = sorted(set(t["round"]["relocked"]) | set(wrong))
            locks = [x[col] for x in gpu_locks()[:len(want)]]
            still = [i for i, v in enumerate(locks) if v is not None and v != want[i]]
            if still:
                log.warning("OC tune: %s lock still wrong on GPU %s", tu.field, ",".join(map(str, still)))
        t["round"]["locks"] = locks
        return locks

    def tick_tune(self, now):
        t = self.tune
        r = t["round"]
        if t["stop"]:
            return self.end_tune("stopped", None)
        new = [x for x in gpu_xids() if x[0] > self.xid_mark]
        if new:
            self.xid_mark = max(x[0] for x in new)
            t["xids"] += len(new)
            idx = {b: i for i, b in enumerate(t["buses"])}
            bad = {idx[xid_bus(pci)] for _, pci, _ in xid_culprits(new) if xid_bus(pci) in idx}
            log.warning("OC tune: GPU error %s", xid_text(new, t["buses"]))
            fatal = [(p, c) for _, p, c in new if c in self.XID_FATAL]
            if fatal:  # the GPU is gone until a reboot: another step would only make it worse
                tu = t["tuner"]
                hung = sorted({idx[xid_bus(p)] for p, _ in fatal if xid_bus(p) in idx})
                if hung and tu.phase not in ("base", "validate") and getattr(tu, "direction", 1) > 0:
                    # rig2, PRL: GPU1's GSP hung 0-5 s after its core offset went from +270 to +300
                    t["fatal"] = {"field": tu.field, "gpus": {i: tu.cur[i] for i in hung}}
                    log.warning("OC tune: GPU %s hung at %s %s: never tried again on these GPUs",
                                ",".join(map(str, hung)), tu.field, " ".join(str(tu.cur[i]) for i in hung))
                t["steps"].append({"t": now, "phase": t["tuner"].phase, "values": list(t["tuner"].cur),
                                   "hs": [None] * len(t["buses"]), "event": "GPU error (fatal)",
                                   "bad": sorted(bad)})
                return self.end_tune(None, "%s: the GPU needs a reboot of the rig" % ", ".join(
                    "Xid %d on %s" % (c, p) for p, c in fatal))
            return self.tune_round_done(now, bad, "GPU error", restart=True)
        if not self.child.alive():
            return self.tune_round_done(now, set(), "miner exited", restart=True)
        khs, st = self.child.stats()
        if r["hashing"] is None:
            if khs > 0:
                r["hashing"] = now
            elif now - r["started"] > self.TUNE_NO_HASH_SEC:
                if r["restarted"] and t["xids"]:
                    return self.end_tune(None, "no hashrate after a GPU error: reboot the rig")
                return self.tune_round_done(now, set(), "no hashrate", restart=True)
            return
        ar = st.get("ar") if isinstance(st, dict) else None
        rej = ar[1] if isinstance(ar, list) and len(ar) > 1 and isinstance(ar[1], (int, float)) else None
        acc = ar[0] if isinstance(ar, list) and ar and isinstance(ar[0], (int, float)) else None
        if now - r["hashing"] < self.TUNE_SETTLE_SEC:
            r["rej"], r["acc"] = rej, acc
            self.tune_bad_shares(r, True)
            return
        bad, why = self.tune_bad_shares(r, now - r["hashing"] < self.TUNE_SETTLE_SEC)
        if bad:
            return self.tune_round_done(now, bad, why, restart=False)
        if r.get("gpu_shares") is None and self.tune_rejects_failed(r, acc, rej):
            return self.tune_round_done(now, set(), "rejected shares", restart=False)
        if now - (r.get("checked") or 0) >= self.TUNE_LOCK_CHECK_SEC:
            r["checked"] = now
            self.tune_check_locks("while measuring")
        per = per_gpu_hashrate(st, t["buses"])
        for i, rd in enumerate(gpu_readings()[:len(t["buses"])]):
            if rd:
                r["w"][i].append(rd[0])
                r["temp"][i].append(rd[1])
                r["mhz"][i].append(rd[2])
        if t.get("what") == "auto":
            for i, rd in enumerate(gpu_extra_readings()[:len(t["buses"])]):
                if rd:
                    r["pcap"][i].append(1.0 if rd[0] else 0.0)
                    r["memutil"][i].append(rd[1])
        for i, v in enumerate(per):
            if v:
                r["samples"][i].append(v)
                r["zero"][i] = 0
            elif khs > 0:
                r["zero"][i] += 1
        bad = {i for i, z in enumerate(r["zero"]) if z >= 3}
        if bad:
            return self.tune_round_done(now, bad, "no hashrate", restart=True)
        length = t["validate_sec"] if t["tuner"].phase == "validate" else t["measure_sec"]
        measured = now - r["hashing"] - self.TUNE_SETTLE_SEC
        if measured >= length:
            self.tune_round_done(now, set(), None, restart=False)
        elif (t.get("what") == "auto" and t["tuner"].phase != "validate"
              and measured >= self.TUNE_MEASURE_MIN_SEC and self.tune_steady(r)):
            r["early"] = int(measured)  # steady hashrate: no need to measure the whole step
            self.tune_round_done(now, set(), None, restart=False)

    def tune_steady(self, r):
        """True when every GPU's hashrate is steady: over the last TUNE_STEADY_SEC, the median of
        the second half within TUNE_STEADY_PCT % of the first half's."""
        n = max(4, int(self.TUNE_STEADY_SEC // self.TICK_SEC))
        for x in r["samples"]:
            if len(x) < n:
                return False
            a, b = median(x[-n:-n // 2]), median(x[-n // 2:])
            if not a or abs(b - a) / a * 100 > self.TUNE_STEADY_PCT:
                return False
        return True

    def tune_bad_shares(self, r, settling):
        """Per-GPU share counters (KRig, SRBMiner, Rigel): the GPUs to fail now, and why. A share the
        GPU computed wrong (SRBMiner compute error, Rigel invalid share) fails it at once; rejected
        shares (stale ones counted in, by SRBMiner) only from TUNE_REJ_MIN of them on that GPU in
        the step and over TUNE_REJ_PCT % of its shares. While settling, only the starting counters are read. ({}, None) when fine."""
        t = self.tune
        if self.child is None or not hasattr(self.child, "gpu_shares"):
            return set(), None
        g = self.child.gpu_shares()
        if not g:
            if settling:
                r["gpu_shares"] = None
            return set(), None
        idx = {b: i for i, b in enumerate(t["buses"])}
        n = len(t["buses"])
        cur = {"acc": [0] * n, "rej": [0] * n, "err": [0] * n if g.get("err") is not None else None}
        for k, b in enumerate(g["bus"]):
            if b in idx:
                cur["acc"][idx[b]] = g["acc"][k]
                cur["rej"][idx[b]] = g["rej"][k]
                if cur["err"] is not None:
                    cur["err"][idx[b]] = g["err"][k]
        if settling or not r.get("gpu_shares"):
            r["gpu_shares"] = cur
            return set(), None
        start = r["gpu_shares"]
        if cur["err"] is not None and start.get("err") is not None:
            bad = {i for i in range(n) if cur["err"][i] - start["err"][i] >= 1}
            if bad:
                return bad, "invalid shares"
        d_rej = [cur["rej"][i] - start["rej"][i] for i in range(n)]
        d_acc = [cur["acc"][i] - start["acc"][i] for i in range(n)]
        bad = {i for i in range(n) if d_rej[i] >= self.TUNE_REJ_MIN
               and d_rej[i] * 100.0 > self.TUNE_REJ_PCT * max(1, d_rej[i] + d_acc[i])}
        return (bad, "rejected shares") if bad else (set(), None)

    def tune_rejects_failed(self, r, acc, rej):
        """True when the step's rejected shares (since the settle time) show an unstable GPU: at
        least TUNE_REJ_MIN of them and more than TUNE_REJ_PCT % of the step's shares. One or two
        stale shares (pool latency, counted as rejected by the miners) do not fail a step."""
        if rej is None or r.get("rej") is None:
            return False
        d_rej = rej - r["rej"]
        d_acc = acc - r["acc"] if acc is not None and r.get("acc") is not None else 0
        if d_rej < self.TUNE_REJ_MIN:
            return False
        return d_rej * 100.0 > self.TUNE_REJ_PCT * max(1, d_acc + d_rej)

    def tune_round_done(self, now, bad, why, restart):
        t = self.tune
        tu = t["tuner"]
        hs = [median(x) if x else None for x in t["round"]["samples"]]
        before = list(tu.cur)
        r = t["round"]
        t["steps"].append({"t": now, "phase": tu.phase, "values": before, "hs": hs,
                           "w": [round(median(x)) if x else None for x in r["w"]],
                           "temp": [max(x) if x else None for x in r["temp"]],
                           "mhz": [round(median(x)) if x else None for x in r["mhz"]],
                           "event": why, "bad": sorted(bad), "locks": r.get("locks") or [], "early": r.get("early"),
                           "relocked": r.get("relocked") or []})
        if tu.phase in ("base", "probe") and not why and not any(hs):
            return self.end_tune(None, "the miner gives no hashrate per GPU, cannot tune with it")
        avg = lambda x: sum(x) / len(x) if x else None
        field = tu.field  # before the result: an automatic tuning may go to its next stage
        if t.get("what") == "auto" and now - t["started"] >= self.TUNE_AUTO_MAX_SEC and not tu.out_of_time:
            log.info("OC tune %s: %d h spent, climbing ends here, then the validation", t["key"],
                     self.TUNE_AUTO_MAX_SEC // 3600)
            tu.time_up()
        action = tu.result(hs, bad, why, w=[median(x) if x else None for x in r["w"]],
                           mhz=[median(x) if x else None for x in r["mhz"]],
                           temp=[max(x) if x else None for x in r["temp"]],
                           extra={"pcap": [avg(x) for x in r.get("pcap") or []],
                                  "memutil": [median(x) if x else None for x in r.get("memutil") or []]})
        log.info("OC tune %s: %s %s -> %s%s; next: %s", t["key"], field, " ".join(map(str, before)),
                 " ".join(fmt_hashrate(h) if h else "-" for h in hs),
                 " (%s on GPU %s)" % (why, ",".join(map(str, sorted(bad))) or "?") if why else "",
                 action if action in ("done", "abort") else "%s %s" % (tu.phase, " ".join(map(str, tu.cur))))
        if action == "done":
            return self.end_tune("done", None)
        if action == "abort":
            return self.end_tune(None, tu.error)
        self.save_running_tune(now)
        self.tune_apply(now, restart=restart)

    def save_running_tune(self, now):
        """Save the running tuning after each step: a crash of hiveswitch (or a hung GPU that takes
        the rig down) no longer loses what it measured. Marked interrupted at the next start."""
        t = self.tune
        try:
            res = self.tune_record(now, t)
            res.pop("phase", None)
            res["last"] = list(t["steps"][-1]["values"]) if t["steps"] else list(t["tuner"].cur)
            res.pop("final", None)
            res["summary"] = t["tuner"].summary(last=res["last"])
            res["running"] = True
            if t.get("what") == "auto":
                self.save_card_hints(t)
            self.state["tune"] = res
            save_json(self.state_path, self.state)
        except Exception as e:  # never stop a tuning for its report
            log.warning("OC tune: cannot save the running tuning (%s)", e)

    def end_tune(self, reason, error):
        t, self.tune = self.tune, None
        tu, now = t["tuner"], time.time()
        res = self.tune_record(now, t)
        res.pop("phase", None)
        res["summary"] = tu.summary()
        if reason != "done":  # nothing final: keep the values of the last step tried
            res["last"] = list(t["steps"][-1]["values"]) if t["steps"] else list(tu.cur)
            res.pop("final", None)
            res["summary"] = tu.summary(last=res["last"])
        if t.get("what") == "auto" or t.get("fatal"):
            self.save_card_hints(t)
        if reason == "done" and t.get("what") == "auto":
            algo = (t["algo"] or "").lower()
            miner = (self.coins.get(t["key"]) or {}).get("miner")
            final = normalize_oc(tu.final_oc())
            line = oc_line(t["algo"], final, self.forced_miner(t["key"]))
            res["line"] = line
            res["summary"] = tu.summary()
            label = self.oc_for(self.coins[t["key"]])[0] if t["key"] in self.coins else None
            if label not in ("tuned", "hive", "stock"):
                note = ("your Extra config has an oc line for %s: it is used, not this one. To use this one, "
                        "put it in Extra config%s: %s" % (
                            algo, "" if " miner=" in line and label == algo else " in place of yours", line))
            else:
                tkey, _ = self.tuned_entry(algo, miner)
                if tkey == algo and miner:
                    del self.state["tuned_oc"][algo]  # saved before 1.1.15: now this miner's
                self.state.setdefault("tuned_oc", {})[oc_key(algo, miner)] = {
                    "oc": final, "goal": t.get("goal"), "t": now, "coin": t["key"],
                    "steps": [list(x) for x in getattr(tu, "history", [])]}
                note = ("used from now on for %s (no oc line for it in Extra config; an oc line would win): %s"
                        % (algo, line))
                self.measured_from_tune(t, algo, now)
            log.info("OC tune %s (automatic, %s) done in %d min:\n  %s\n  %s\n  Full report: --tune-status",
                     t["key"], t.get("goal"), res["minutes"], "\n  ".join(tu.summary()), note)
            hive_message("success", "hiveswitch: OC tuning of %s done, %s" % (t["key"], note))
        elif reason == "done":
            line = oc_line(t["algo"], tu.final_oc(), self.forced_miner(t["key"]))
            res["line"] = line
            log.info("OC tune %s done in %d min:\n  %s\n  Put this line in Extra config (hiveswitch does "
                     "not change your config): %s\n  Full report: --tune-status", t["key"], res["minutes"],
                     "\n  ".join(tu.summary()), line)
            hive_message("success", "hiveswitch: OC tuning of %s done. Put in Extra config: %s" % (t["key"], line))
        else:
            res["error"] = error or reason
            log.warning("OC tune %s ended: %s; your config OC is used again\n  %s", t["key"], res["error"],
                        "\n  ".join(res["summary"]))
            hive_message("danger" if error and "reboot" in error else "warning",
                         "hiveswitch: OC tuning of %s ended: %s" % (t["key"], res["error"]))
        self.state["tune"] = res
        save_json(self.state_path, self.state)
        self.oc_current = None  # the configured OC goes back on at the next start
        self.last_eval = 0
        self.start(t["back"], "after OC tune", record=False)

    def measured_from_tune(self, t, algo, now):
        """The validation run of an automatic tuning measured the hashrate and power with the tuned
        OC: the profit ranking uses them at once, for every coin of the algo mined with the same
        miner (no benchmark needed)."""
        last = t["steps"][-1] if t["steps"] else {}
        hs_list, w_list = last.get("hs") or [], last.get("w") or []
        if not hs_list or any(h is None for h in hs_list):
            return
        total, watts = sum(hs_list), sum(w for w in w_list if w) or None
        miner = self.coins[t["key"]].get("miner")
        for k, c in self.coins.items():
            if (c.get("algo") or "").lower() != algo or c.get("miner") != miner or c.get("oc"):
                continue
            m = {"hs": total, "n": self.MIN_SAMPLES, "t": now, "oc": self.oc_sig(k), "miner": miner, "tuned": now}
            if watts:
                m["w"] = round(watts, 1)
            self.state.setdefault("measured", {})[k] = m
        log.info("OC tune %s: %s at %s%s with the tuned OC, used in the profit ranking", t["key"], algo,
                 fmt_hashrate(total), ", %d W" % watts if watts else "")

    def check_tuned_errors(self, exited=False):
        """A GPU error (Xid) while mining with a tuned OC: that GPU goes one step back on the last
        clock the tuning raised, and the miner restarts. After TUNE_HEAL_MAX of them the tuned OC
        of the algo is dropped (back to no OC; not tuned again) and the user is told."""
        if not self.child or (not exited and not self.child.alive()) or self.oc_current != "tuned" \
                or self.bench or self.tune:
            return False
        key = self.child.coin["key"]
        algo = (self.child.coin.get("algo") or "").lower()
        tkey, entry = self.tuned_entry(algo, self.child.coin.get("miner"))
        if key not in self.coins or not entry:
            return False
        new = [x for x in gpu_xids() if x[0] > self.xid_mark]
        if not new:
            return False
        self.xid_mark = max(x[0] for x in new)
        buses = gpu_buses()
        idx = {b: i for i, b in enumerate(buses)}
        n = len(buses) or 1
        bad = sorted({idx[xid_bus(p)] for _, p, _ in xid_culprits(new) if xid_bus(p) in idx}) or list(range(n))
        what = xid_text(new, buses)
        old_sig = self.oc_sig(key)
        steps = entry.get("steps") or []
        entry["heals"] = entry.get("heals", 0) + 1
        if entry["heals"] > self.TUNE_HEAL_MAX or not steps:
            del self.state["tuned_oc"][tkey]
            self.state.setdefault("tuned_dropped", {})[tkey] = {"t": time.time(), "what": what,
                                                               "coin": entry.get("coin")}
            log.error("GPU error with the tuned OC of %s (%s), %d times: tuned OC dropped, %s runs without OC "
                      "(an oc line in Extra config sets one)", algo, what, entry["heals"], algo)
            hive_message("danger", "hiveswitch: GPU errors with the tuned OC of %s (%s): tuned OC dropped, "
                         "back to no OC for it" % (algo, what))
        else:
            ups = [x for x in steps if x[2] > 0]
            field, step, direction = (ups or steps)[-1]
            oc = dict(entry["oc"])
            vals = per_gpu_values(oc, field, n)
            for i in bad:
                vals[i] -= step * direction
            oc[field] = " ".join(map(str, vals))
            entry["oc"] = oc
            entry["healed"] = (entry.get("healed") or [])[-9:] + [
                {"t": time.time(), "gpus": bad, "field": field, "by": -step * direction, "what": what}]
            log.warning("GPU error with the tuned OC of %s (%s): %s one step back on GPU %s (%d/%d), miner "
                        "restarted", algo, what, field, ",".join(map(str, bad)), entry["heals"], self.TUNE_HEAL_MAX)
            hive_message("warning", "hiveswitch: GPU error with the tuned OC of %s (%s): %s one step back on GPU %s"
                         % (algo, what, field, ",".join(map(str, bad))))
            new_sig = self.oc_sig(key)
            for m in self.state["measured"].values():  # one step changes the hashrate very little
                if isinstance(m, dict) and m.get("oc") == old_sig:
                    m["oc"] = new_sig
        save_json(self.state_path, self.state)
        self.oc_current = None
        self.start(key, "GPU error with the tuned OC", record=False)
        return True

    # -- OC table (hs --oc, /oc) ----------------------------------------- #
    def oc_table(self):
        """One row per algo of the coins (and per coin with its own oc line): where its OC comes from,
        the values, the automatic tuning and its step backs after GPU errors."""
        tuned_all = self.state.get("tuned_oc") or {}
        dropped = self.state.get("tuned_dropped") or {}
        cur = self.child.coin if self.child and self.child.alive() else None
        if cur and cur.get("key") == "DEVFEE":
            cur = self.coins.get(getattr(self, "fee_user_key", None))
        groups = collections.OrderedDict()
        for key in sorted(self.coins, key=lambda k: ((self.coins[k].get("algo") or "").lower(), k)):
            c = self.coins[key]
            algo = (c.get("algo") or "").lower()
            label, oc = self.oc_for(dict(c, key=key))
            gid = (algo, c.get("miner"), key if label == key else "")
            g = groups.setdefault(gid, {"algo": algo, "coins": [], "label": label, "oc": oc})
            g["coins"].append(key)
        miners = collections.defaultdict(set)  # algo -> miners of its coins
        for algo, miner, _ in groups:
            miners[algo].add(miner)
        rows = []
        for (algo, miner, own), g in groups.items():
            label, oc = g["label"], g["oc"]
            source = {"hive": "flight sheet", "stock": "stock", "tuned": "tuned"}.get(
                label, "oc line (coin)" if own else "oc line")
            if label in ("hive", "stock"):
                hive = self.hive_oc()
                oc = hive if label == "hive" else None
            if label == "stock":  # as set_oc: stock clocks with the flight sheet's power limit
                pl = (hive or {}).get("pl", "0")
                values = ("stock clocks, pl %s (flight sheet)" % pl if pl != "0" else
                          "flight sheet OC: %s" % oc_label(hive) if hive else "stock clocks")
            else:
                values = oc_label(oc) if oc else ("?" if label == "hive" else "none")
            shown = "%s (%s)" % (algo, miner) if len(miners[algo]) > 1 or "@" in label else algo
            row = {"algo": shown, "coins": g["coins"], "source": source, "oc": values,
                   "mining": bool(cur and cur.get("key") in g["coins"])}
            tkey, t = self.tuned_entry(algo, miner)
            if t:
                row["tuned"] = {"t": t.get("t"), "coin": t.get("coin"), "goal": t.get("goal"),
                                "oc": oc_label(t.get("oc") or {}), "used": label == "tuned",
                                "step_backs": t.get("heals", 0), "max": self.TUNE_HEAL_MAX,
                                "last": (t.get("healed") or [None])[-1]}
            drop = dropped.get(oc_key(algo, miner)) or dropped.get(algo)
            if drop:
                row["dropped"] = drop
            rows.append(row)
        return rows

    def oc_text(self):
        when = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "?"
        rows = self.oc_table()
        if not rows:
            return "no coins\n"
        wa = max(len(r["algo"]) for r in rows)
        wc = max(len(",".join(r["coins"])) for r in rows)
        out = ["OC per algo (* = mining now). Sources: oc line = Extra config, tuned = automatic tuning, "
               "flight sheet = HiveOS OC, stock = stock clocks with the flight sheet's power limit", ""]
        for r in rows:
            out.append("%s %-*s  %-*s  %-14s %s" % ("*" if r["mining"] else " ", wa, r["algo"], wc,
                                                  ",".join(r["coins"]), r["source"], r["oc"]))
            pad = " " * (wa + wc + 6)
            t = r.get("tuned")
            if t:
                txt = "tuned %s on %s (%s)" % (when(t["t"]), t["coin"] or "?", t["goal"] or "manual")
                if not t["used"]:
                    txt += ", not used (an oc line wins): %s" % t["oc"]
                if t["step_backs"]:
                    last = t["last"] or {}
                    txt += "; %d automatic step back(s) after GPU errors (at %d the tuned OC is dropped)" % (
                        t["step_backs"], t["max"] + 1)
                    if last:
                        txt += ", last %s: %s %+d on GPU %s (%s)" % (
                            when(last.get("t")), last.get("field"), last.get("by", 0),
                            ",".join(map(str, last.get("gpus") or [])), last.get("what"))
                out.append(pad + txt)
            d = r.get("dropped")
            if d and not t:
                out.append(pad + "tuned OC dropped %s after repeated GPU errors (%s); not tuned again"
                           % (when(d.get("t")), d.get("what")))
        live = gpu_live_text(gpu_live())
        if live:
            out += [""] + live
        return "\n".join(out) + "\n"

    # -- self-update ------------------------------------------------------ #
    def maybe_update(self, now):
        """Install a newer release if there is one. Returns True if the daemon must restart."""
        self.last_update_check = now
        if not self.auto_update:
            return False
        return self_update(self.state, self.state_path, now)

    # -- developer fee ---------------------------------------------------- #
    def start_fee(self, now):
        user_key = self.child.coin["key"]
        job = dev_fee_job(self.job(user_key), self.fee_worker)
        if job is None:  # no fee route on this coin: nothing to mine for the developer
            return
        slot = self.fee.s["owed"]
        try:
            ensure_miner(job["miner"])
        except Exception as e:
            log.warning("dev fee: cannot prepare %s (%s), retrying in 1 h", job["miner"], e)
            self.fee_retry_at = now + 3600
            return
        if not pool_reachable(job["url"]):  # network down: keep the user's miner, try again soon
            log.warning("dev fee: pool %s unreachable (network down?), retrying in 5 min", job["url"])
            self.fee_retry_at = now + 300
            return
        self.launch(job)
        self.fee_url = job["url"]
        self.in_fee = True
        self.fee_user_key = user_key
        self.fee_started = now
        self.fee_mining_since = None
        self.fee_slot = slot
        self.fee_paid = 0.0
        self.fee_saved = now
        log.info("dev fee: mining %.0f s for the developer (%s%% of mining time) as %s, then back to %s",
                 slot, DEV_FEE_PCT, job["user"] if "/" in job["user"] else job["pass"], user_key)

    def has_fee(self, key):
        """True if a fee slot can mine `key` (same coin, miner and server for the developer)."""
        return key in self.coins and dev_fee_job(self.job(key), self.fee_worker) is not None

    def accrue_fee(self, dt):
        """Fee time accrues only while the user's coin has a fee route: none is owed on other coins."""
        if self.has_fee(self.state.get("current")):
            self.fee.accrue(dt)

    def end_fee(self, reason):
        self.in_fee = False
        log.info("dev fee: %s, back to %s", reason, self.fee_user_key)
        save_json(self.state_path, self.state)
        self.start(self.fee_user_key, "after dev fee", record=False)

    def tick_fee(self, now):
        if not self.child.alive():
            log.warning("dev fee: miner exited, retrying in 1 h")
            self.fee_retry_at = now + 3600
            return self.end_fee("miner exited")
        if self.fee_mining_since is None:
            khs, _ = self.child.stats()
            if khs > 0:
                self.fee_mining_since = now
                log.info("dev fee: hashrate after %.0f s, slot timer started", now - self.fee_started)
            elif now - self.fee_started > 180:
                if not pool_reachable(getattr(self, "fee_url", "")):  # the network, not the GPU
                    log.warning("dev fee: no hashrate after 3 min, pool unreachable (network down?), "
                                "retrying in 10 min")
                    self.fee_retry_at = now + 600
                    return self.end_fee("pool unreachable")
                log.warning("dev fee: no hashrate after 3 min (GPU not supported?), retrying in 6 h")
                self.fee_retry_at = now + 6 * 3600
                return self.end_fee("no hashrate")
        else:
            mined = min(now - self.fee_mining_since, self.fee_slot)  # paid as mined: see DevFeeLedger.pay
            done = mined >= self.fee_slot
            self.fee.pay(mined - self.fee_paid, slot_done=done)
            self.fee_paid = mined
            if done:
                return self.end_fee("slot done (%.0f s)" % self.fee_slot)
            if now - self.fee_saved >= 60:
                self.fee_saved = now
                save_json(self.state_path, self.state)

    def shown_key(self, child):
        """Coin shown on the HiveOS line: the user's coin during a dev fee slot."""
        key = child.coin["key"]
        if key == "DEVFEE":
            return getattr(self, "fee_user_key", None) or key
        return key

    def activity(self, child):
        """What the miner is doing, for the HiveOS miner line: 'RVN', 'RVN bench'.

        A dev fee slot shows the user's coin: the 1 % fee is disclosed in the README and every
        slot is logged (and on /status); a "dev fee" label left on a slowly refreshed dashboard
        made it look much longer than it is."""
        key = self.shown_key(child)
        if key != child.coin["key"]:
            return key
        if self.bench and self.bench["key"] == key:
            return "%s bench" % key
        if getattr(self, "tune", None) and self.tune["key"] == key:
            return "%s %s" % (key, self.tune_label())
        return key

    def tune_label(self, now=None):
        """Short tuning status for the HiveOS miner line: 'tune probe #2', 'tune raise core #7',
        'tune raise core fine #9' (every GPU still climbing is at the small step: near the end of
        the stage), 'tune core_lock #4' (manual), 'tune validate 12/30m'."""
        t = self.tune
        tu = t["tuner"]
        name = getattr(tu, "stage_name", None) or tu.field or "OC"
        if tu.phase == "validate" or name == "validate":
            r = t.get("round") or {}
            done = int(((now or time.time()) - r["started"]) // 60) if r.get("started") else 0
            return "tune validate %d/%dm" % (min(done, t["validate_sec"] // 60), t["validate_sec"] // 60)
        gstep, state = getattr(tu, "gstep", None), getattr(tu, "state", None)
        fine, step = getattr(tu, "fine", 0), getattr(tu, "step", 0)
        climbing = [g for g, st in zip(gstep or [], state or []) if st == "climb"]
        if climbing and 0 < fine < step and all(g <= fine for g in climbing):
            name += " fine"
        return "tune %s #%d" % (name, len(t["steps"]) + 1)

    def hiveos_stats(self):
        with self.lock:
            child = self.child
        if not child or not child.alive():
            return {"khs": 0, "stats": None}
        khs, stats = child.stats()
        if isinstance(stats, dict):
            if "temp" not in stats and stats.get("bus_numbers"):
                sensors = gpu_sensors()
                if sensors:
                    stats["temp"] = [sensors.get(b, (0, 0))[0] for b in stats["bus_numbers"]]
                    stats["fan"] = [sensors.get(b, (0, 0))[1] for b in stats["bus_numbers"]]
            stats.setdefault("uptime", int(time.time() - child.started))
            # e.g. "0.14.2 PRL 8.01$/d", "0.14.2 XEL bench (top PRL 8.01$/d)"; miner name in the log
            tuning = getattr(self, "tune", None) and self.tune["key"] == self.shown_key(child)
            stats["ver"] = "%s %s%s" % (VERSION, self.activity(child),  # a tuning: its step, not "measuring"
                                        "" if tuning else self.top_label(self.shown_key(child)))
            if child.coin.get("algo"):
                stats["algo"] = child.coin["algo"]
        return {"khs": khs, "stats": stats, "coin": child.coin["key"]}

    def serve_api(self):
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path, _, query = self.path.partition("?")
                if path.rstrip("/") == "/bench/status":
                    data = daemon.bench_status_text().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if path.rstrip("/") == "/bench":
                    coin = dict(kv.partition("=")[::2] for kv in query.split("&") if kv).get("coin")
                    try:
                        body = {"queued": daemon.request_bench(coin),
                                "note": "starts within a few seconds, about 5 min per coin; see the log"}
                    except HiveSwitchError as e:
                        body = {"error": str(e)}
                elif path.rstrip("/") == "/tune":
                    q = dict(kv.partition("=")[::2] for kv in query.split("&") if kv)
                    try:
                        if q.get("stop"):
                            body = {"note": daemon.stop_tune()}
                        elif q.get("coin"):
                            body = {"note": daemon.request_tune(q["coin"], q.get("pl"), q.get("what") or "core",
                                                                q.get("step"), q.get("minutes"), q.get("validate"),
                                                                q.get("keep"), q.get("goal") or "auto",
                                                                q.get("start") or "oc"),
                                    "follow": "hs --log | grep 'OC tune'"}
                        else:
                            body = daemon.tune_status()
                    except HiveSwitchError as e:
                        body = {"error": str(e)}
                elif path.rstrip("/") == "/oc" and "json" in query:
                    body = daemon.oc_table()
                elif path.rstrip("/") in ("/profit", "/tune/report", "/history", "/oc"):
                    p = path.rstrip("/")
                    if p == "/oc":
                        text = daemon.oc_text()
                    elif p == "/history":
                        coin = dict(kv.partition("=")[::2] for kv in query.split("&") if kv).get("coin")
                        text = daemon.history_text(coin)
                    else:
                        last = dict(kv.partition("=")[::2] for kv in query.split("&") if kv).get("last")
                        text = daemon.profit_text() if p == "/profit" else daemon.tune_report_text(
                            int(last) if last and last.isdigit() and int(last) > 0 else None)
                    data = text.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                elif self.path.rstrip("/") == "/hiveos":
                    body = daemon.hiveos_stats()
                elif self.path.rstrip("/") == "/status":
                    body = {"version": VERSION, "coins": sorted(daemon.coins),
                            "state": {k: v for k, v in daemon.state.items() if k != "profit_hist"},
                            "benchmark": daemon.bench and {"coin": daemon.bench["key"]},
                            "tune": daemon.tune and {"coin": daemon.tune["key"]},
                            "pools": {k: {"urls": c["urls"], "active": daemon.job(k)["url"]}
                                      for k, c in daemon.coins.items()},
                            "devfee": {"pct": DEV_FEE_PCT, "period_sec": DEV_FEE_PERIOD_SEC,
                                       "worker": daemon.fee_worker,
                                       "active": daemon.in_fee, "routes": DEV_FEE_ROUTES_TEXT}}
                else:
                    self.send_error(404)
                    return
                data = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", self.api_port), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv

    def stop(self, *_):
        self.stopping = True

    def run(self):
        log.info("hiveswitch %s, worker %s, coins: %s", VERSION, self.worker, ", ".join(self.coins))
        install_commands()
        for key, c in self.coins.items():
            log.info("coin %s: %s via %s, user %s", key, c["algo"], c["url"], c["user"])
        for algo, oc in sorted(self.oc_by_algo.items()):
            log.info("OC for %s: %s", algo, oc_label(oc) or "driver defaults")
        log.info("other algos: the flight sheet's OC on its own algo, the tuned OC if any, else stock clocks "
                 "with the flight sheet's power limit (hs --oc shows them all)")
        for key, c in self.coins.items():
            if len(c["urls"]) > 1:
                log.info("%s pools: %s (backups used if the first one fails)", key, ", ".join(c["urls"]))
        log.info("developer fee: %s%% of mining time (about %.0f s every %.0f min), mined for the hiveswitch "
                 "developer on the coin you mine, as worker %s. Thank you for supporting the project!",
                 DEV_FEE_PCT, DEV_FEE_PERIOD_SEC * DEV_FEE_PCT / 100, DEV_FEE_PERIOD_SEC / 60, self.fee_worker)
        nofee = [k for k in self.coins if not self.has_fee(k)]
        if nofee:
            log.info("no developer fee on %s (no slot on the same coin and pool)", ", ".join(nofee))
        for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGHUP", None)):
            if sig:
                signal.signal(sig, self.stop)
        if self.auto_update:
            log.info("auto-update: on (checks github.com/%s %s; option auto_update=off to disable, "
                     "auto_update=6h to change how often)", UPDATE_REPO, fmt_interval(self.update_every))
        else:
            log.info("auto-update: off")
        if self.maybe_update(time.time()):
            self.restart_after = True
            return
        srv = self.serve_api()
        try:
            last_tick = time.time()
            while not self.stopping:
                now = time.time()
                dt, last_tick = now - last_tick, now
                if self.in_fee:
                    self.tick_fee(now)
                    time.sleep(self.TICK_SEC)
                    continue
                if self.bench:
                    self.accrue_fee(dt)  # benchmarks mine on the user's own pool
                    self.tick_bench(now)
                    time.sleep(self.TICK_SEC)
                    continue
                if self.tune_request and not self.tune:
                    self.begin_tune(now)
                if self.tune:
                    self.accrue_fee(dt)  # tuning mines on the user's own pool; fee slot after it
                    self.tick_tune(now)
                    time.sleep(self.TICK_SEC)
                    continue
                if now - self.last_eval >= self.EVAL_SEC or self.child is None:
                    self.last_eval = now
                    self.evaluate()
                else:
                    self.check_child()
                if now - self.last_pool_check >= self.POOL_CHECK_SEC:
                    self.last_pool_check = now
                    self.check_hive_oc()
                    self.check_tuned_errors()
                    self.check_pool(now)
                if self.child and self.child.alive() and self.child.coin["key"] in self.coins:
                    self.accrue_fee(dt)
                    if self.fee.due() and now >= self.fee_retry_at and now - self.child.started > 60:
                        self.start_fee(now)
                    elif not self.in_fee:
                        self.maybe_bench(now)
                        self.maybe_autotune(now)
                if now - self.last_sample >= self.SAMPLE_SEC:
                    self.last_sample = now
                    self.sample()
                if now - self.last_update_check >= self.update_every and self.maybe_update(now):
                    self.restart_after = True
                    break
                time.sleep(self.TICK_SEC)
        finally:
            if self.child:
                self.child.stop()
            if self.oc_current != "hive":
                self.set_oc({"key": "", "algo": ""})  # back to the HiveOS OC
            save_json(self.state_path, self.state)
            srv.shutdown()
            log.info("stopped")


def tune_cli(args):
    """--tune / --tune-status / --tune-stop: talk to the running hiveswitch."""
    if args.tune and not args.pl and args.what != "auto":
        print("--pl is required with --tune (except --what auto): the power limit (W) used while tuning, "
              "never exceeded, e.g. --tune PRL --pl 280")
        return 2
    url = "http://127.0.0.1:%d/tune" % args.api_port
    if args.tune_status and not (args.tune or args.tune_stop):
        try:
            with urllib.request.urlopen(url + "/report" + ("" if args.all else "?last=3"), timeout=10) as resp:
                print(resp.read().decode("utf-8"), end="")
            return 0
        except Exception as e:
            print("hiveswitch is not answering on %s (%s); is the miner running?" % (url, e))
            return 1
    if args.tune_stop:
        url += "?stop=1"
    elif args.tune:
        url += "?coin=%s&what=%s" % (args.tune, args.what)
        if args.pl:
            url += "&pl=%d" % args.pl
        if args.what == "auto":
            url += "&goal=%s" % args.goal
        if args.start != "oc":
            url += "&start=%s" % args.start
        for name in ("step", "minutes", "validate"):
            if getattr(args, name) is not None:
                url += "&%s=%d" % (name, getattr(args, name))
        if args.keep:
            if not re.fullmatch(r"\d+(,\d+)*", args.keep.replace(" ", "")):
                print("--keep takes GPU indexes separated by commas, e.g. --keep 0 or --keep 0,2")
                return 2
            url += "&keep=%s" % args.keep.replace(" ", "")
    try:
        body = http_get_json(url, timeout=10)
    except Exception as e:
        print("hiveswitch is not answering on %s (%s); is the miner running?" % (url, e))
        return 1
    print(json.dumps(body, indent=2))
    return 1 if "error" in body else 0


LOG_FILE = "/var/log/miner/custom/hiveswitch.log"  # written by h-run.sh (CUSTOM_LOG_BASENAME.log)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    p = argparse.ArgumentParser(prog="hs", usage="hs OPTION (hs alone: this help)",
                                description="hiveswitch: profit-switching miner for HiveOS. The miner itself "
                                "runs from HiveOS; these options talk to it.")
    g = p.add_argument_group("see what it does")
    g.add_argument("--profit", action="store_true", help="the profit ranking of your coins and the day "
                   "averages of the coin mined")
    g.add_argument("--log", nargs="?", const=50, type=int, metavar="LINES",
                   help="follow the log live (Ctrl+C to quit), starting with its last LINES lines (default 50)")
    g.add_argument("--history", nargs="?", const="", metavar="COIN",
                   help="profitability history of COIN (default: the coin mined)")
    g.add_argument("--oc", action="store_true", help="the OC of every algo: its source (oc line, tuned, "
                   "flight sheet, stock), values per GPU, and the automatic step backs after GPU errors")
    g.add_argument("--status", action="store_true", help="full state (JSON): coin mined, measured hashrates, "
                   "switch history, pools in use, fee")
    g.add_argument("--hiveos", action="store_true", help="the stats sent to HiveOS (JSON)")
    g.add_argument("--rank", action="store_true", help="the ranking computed once, from the current config")
    g = p.add_argument_group("benchmarks")
    g.add_argument("--bench", nargs="?", const="", metavar="COIN",
                   help="benchmark COIN now (about 5 min, on your pool), or every coin without COIN")
    g.add_argument("--bench-status", action="store_true", help="measured hashrate and next benchmark of every coin")
    g = p.add_argument_group("OC tuning")
    g.add_argument("--tune", metavar="COIN", help="tune the OC of COIN's algo (needs --pl, except with "
                   "--what auto)")
    g.add_argument("--tune-status", action="store_true", help="show the running or last OC tuning (its last "
                   "3 steps, newest first; --all: every step)")
    g.add_argument("--all", action="store_true", help="with --tune-status: every step")
    g.add_argument("--tune-stop", action="store_true", help="stop the running OC tuning")
    g.add_argument("--pl", type=int, help="power limit in W for --tune, never exceeded")
    g.add_argument("--what", choices=("auto", "core", "mem"), default="core",
                   help="clock to tune (default core); auto: finds what the algo needs and tunes it, the "
                        "result is used at once when Extra config has no oc line for the algo")
    g.add_argument("--goal", choices=("auto", "perf", "eco"), default="auto",
                   help="with --what auto: auto (default: profit after electricity when option power_cost "
                        "is set, else the most hashrate), perf (most hashrate) or eco (profit after "
                        "electricity, or hashrate per watt)")
    g.add_argument("--from", dest="start", choices=("oc", "stock"), default="oc",
                   help="--tune starts from the OC the coin uses now (oc, default) or from the stock clocks "
                        "(stock: no offset, no lock; the power limit of --pl, else the GPUs' default one)")
    g.add_argument("--step", type=int, help="MHz per step for --tune (default 15 on the core, 25 on a "
                   "memory lock, 100 on a memory offset)")
    g.add_argument("--minutes", type=int, help="measure time per step for --tune (default 3, plus 1 to settle)")
    g.add_argument("--validate", type=int, help="minutes of the final validation run for --tune (default 30)")
    g.add_argument("--keep", metavar="GPUS", help="GPU indexes left at their starting value during --tune, "
                   "e.g. 0 or 0,2")
    g = p.add_argument_group("advanced")
    g.add_argument("--config", help="config file (default for --rank: the installed one)")
    g.add_argument("--api-port", type=int, default=40210, help="local API port (default 40210)")
    if not argv:
        p.print_help()
        return 0
    args = p.parse_args(argv)
    if args.log is not None:
        if not os.path.exists(LOG_FILE):
            print("no log at %s yet; is the miner running?" % LOG_FILE)
            return 1
        os.execvp("tail", ["tail", "-n", str(max(0, args.log)), "-f", LOG_FILE])
        return 0  # not reached: tail replaces this process
    if args.status or args.hiveos:
        url = "http://127.0.0.1:%d/%s" % (args.api_port, "status" if args.status else "hiveos")
        try:
            body = http_get_json(url, timeout=10)
        except Exception as e:
            print("hiveswitch is not answering on %s (%s); is the miner running?" % (url, e))
            return 1
        print(json.dumps(body, indent=2))
        return 0
    if args.bench is not None:
        url = "http://127.0.0.1:%d/bench" % args.api_port + ("?coin=%s" % args.bench if args.bench else "")
        try:
            body = http_get_json(url, timeout=10)
        except Exception as e:
            print("hiveswitch is not answering on %s (%s); is the miner running?" % (url, e))
            return 1
        print(json.dumps(body, indent=2))
        return 1 if "error" in body else 0
    if args.history is not None or args.bench_status or args.oc or args.profit:
        url = ("http://127.0.0.1:%d/bench/status" % args.api_port if args.bench_status else
               "http://127.0.0.1:%d/profit" % args.api_port if args.profit else
               "http://127.0.0.1:%d/oc" % args.api_port if args.oc else
               "http://127.0.0.1:%d/history" % args.api_port + ("?coin=%s" % args.history if args.history else ""))
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                print(resp.read().decode("utf-8"), end="")
            return 0
        except Exception as e:
            print("hiveswitch is not answering on %s (%s); is the miner running?" % (url, e))
            return 1
    if args.tune or args.tune_status or args.tune_stop:
        return tune_cli(args)
    if not args.config and args.rank:
        args.config = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    if not args.config:
        p.error("--config is required")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s hiveswitch %(levelname)s %(message)s",
                        stream=sys.stdout)
    try:
        d = Daemon(args.config, args.api_port)
        if args.rank:
            revs = d.revenues()
            ranking = {"revs": revs, "btc_usd": fetch_btc_usd(d.units.fiat),
                       "hashrates": {k: d.hashrate(k) for k in revs}, "skipped": [k for k in d.coins if k not in revs]}
            print("\n".join(ranking_lines(ranking, units=d.units)))
            return 0
        d.run()
        if d.restart_after:
            restart_self()
        return 0
    except HiveSwitchError as e:
        log.error("%s", e)
        # The config may use settings of a newer version: update first if possible.
        if not args.rank and not auto_update_disabled(args.config):
            os.makedirs(DATA_DIR, exist_ok=True)
            state_path = os.path.join(DATA_DIR, "state.json")
            if self_update(load_json(state_path, {}), state_path, time.time()):
                restart_self()
        hive_message("danger", "hiveswitch: %s" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
