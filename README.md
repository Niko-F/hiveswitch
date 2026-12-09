# hiveswitch

Profit-switching **custom miner for HiveOS**. You add it to a flight sheet like
any miner; it runs the real miners (KRig, …) itself, mines the most profitable
of your coins, and shows the usual stats in HiveOS.

- **No HiveOS API token** — works on free farms (HiveOS blocks API keys on them).
- One Python file + the 4 HiveOS hook scripts, standard library only (stock HiveOS Python 3.10).
- Profit = your hashrate × WhatToMine network data − pool fee − miner fee − rejected shares − electricity (optional), compared in BTC and shown in $/day (or €, £, BTC, sat; per hour, day, week or month).
- Anti-flapping: switch only if the best coin leads by `threshold_pct` for `confirm_minutes`, never before `min_hold_minutes`.
- **Benchmarks**: measure your rig's hashrate on a coin from the shell (`hs --bench COIN`), or automatically (`autobench`, `new` by default), so a coin is ready the day it becomes profitable.
- Learns your real hashrate per coin while mining; restarts crashed miners, and the miner
  at once after an NVIDIA GPU error (`Xid`).
- **OC per algorithm** (NVIDIA): applies your OC when it mines another algo than the flight sheet's.
- **Pool failover**: switches to a backup pool when the pool stops working, and goes back later.
- **Auto-update**: install once with a fixed URL, new releases are installed automatically.
- **Automatic OC tuning** per GPU (`option autotune=on`): finds what each algo needs and the
  limit of each card, steps back by itself after a GPU error. Profitability history, and a set of
  [commands](#commands) to see what it does.
- 1 % [developer fee](#developer-fee) to support the project.

> **Set your electricity price** (`option power_cost=0.15`, per kWh, in the currency of `unit`)
> if you pay for it. hiveswitch then ranks the coins on what you really earn after electricity,
> and the automatic OC tuning looks for the most profit, not the most hashrate: it lowers the
> clocks and the power limit that cost more than they bring. Without it, electricity counts as
> free.

> Status: 1.1 — mining daily on a HiveOS rig with 4× RTX 3080 (KRig, SRBMiner-MULTI, Rigel).

**Contents:** [Flight sheet](#flight-sheet) · [Extra config](#extra-config) · **[Commands (`hs`)](#commands)** · [zpool](#zpool-many-algos-one-payout-address) · [Overclocking](#overclocking-per-algorithm-nvidia) · [Automatic OC tuning](#automatic-oc-tuning) · [Benchmarks](#benchmarks) · [Profit ranking](#profit-ranking) · [HiveOS messages](#hiveos-messages) · [Pool failover](#pool-failover) · [Auto-update](#auto-update) · [Developer fee](#developer-fee)

## Supported miners and algorithms

| Miner | Algorithms (`algo` value) | Miner fee |
|---|---|---|
| [KRig](https://github.com/kryptex/krig-miner) 1.8.2 | `pearlhash`, `quantus` (Kryptex pools only) | 0% on Kryptex (3% minimum elsewhere) |
| [SRBMiner-MULTI](https://github.com/doktor83/SRBMiner-Multi) 3.9.3 | `kawpow`, `xelishashv3`, `progpow_epic`, `progpow_zano`, `evrprogpow`, `firopow`, `meowpow`, `autolykos2`, `etchash`, `ethash`, `fishhash`, `qhash`, `heavyhash`, `blake3_decred`, `phihash`, `oggpow`, `verthash`, `xhash`, `sha256d_csd`, `cryptonight_gpu`, `quantus`, `noid` (+ `pearlhash` if forced) | 0–3% depending on algo |
| [Rigel](https://github.com/rigelminer/rigel) 1.23.2 (NVIDIA only) | `alephium`, `abelian`, `autolykos2`, `etchash`, `ethash`, `fishhash`, `karlsenhashv2`, `kawpow` (RVN, QUAI, XNA), `nexapow`, `octopus`, `progpowz`, `sha256ton`, `sha3x`, `sha512256d`, `xelishashv3` | 0.7–2% depending on algo |
| [lolMiner](https://github.com/Lolliedieb/lolMiner-releases) 1.98a | `alephium`, `autolykos2`, `etchash`, `ethash`, `fishhash`, `zelhash` (FLUX), `karlsenhashv2`, `nexapow`, `octopus`, `pyrinhashv2`, `sha512256d` (RXD), `ubqhash`, `sha3x`, `ethashb3` | 0.7–2% depending on algo |
| [ForgeMiner](https://github.com/0xHashRaptor/ForgeMiner) 2.1.4 (closed source, only with `miner=forge`) | `pearlhash`, `quantus` | 1% |

When several miners support an algo, the first one in this table is used (Rigel is
skipped on rigs without NVIDIA GPUs, KRig on pools other than Kryptex, where its fee is
3% or more: SRBMiner mines Pearl and Quantus there for 2%); `miner=lolminer` (or `rigel`, `srbminer`) on a
`coin` or `pool` line chooses. ForgeMiner is used only when chosen: on a 4× RTX 3080 rig it mined Quantus
on Kryptex at 1.918 GH/s against 1.83 for KRig at the same OC, with ~4% CPU instead of three
cores busy (`coin QUANTUS miner=forge`); on Pearl it is about even with KRig once its fee is
counted. Its stale shares count as rejected. Miners are downloaded from their official GitHub releases on first use
(archive hash checked when pinned) into `/hive/miners/custom/hiveswitch-data/miners/`.

Each miner's developer fee for the algo (from its README; KRig 0% on Kryptex, 3% elsewhere)
is deducted from the coin's profit, so that a coin is compared at what you actually get; `/profit`
shows it as "miner fee 2 %". `miner_fee=1.5` on a `coin` line overrides it.

## Flight sheet

Miner: **Custom** → *Setup miner config*:

| Field | Value |
|---|---|
| Miner name | `hiveswitch` |
| Installation URL | `https://github.com/Niko-F/hiveswitch/releases/latest/download/hiveswitch.tar.gz` |
| Hash algorithm | `pearlhash` (the algo whose OC the flight sheet holds) |
| Wallet and worker template | your wallet / account, e.g. `krxXXXX/%WORKER_NAME%` |
| Pool URL | e.g. `stratum+ssl://prl-eu.kryptex.network:8048` |
| Extra config arguments | your pools, coins and options, see below |

With an empty *Extra config*, hiveswitch simply mines the flight sheet's coin (its pool,
wallet and algo). Several pools selected in the flight sheet: the first is the pool, the
others its backups (see [Pool failover](#pool-failover)). As soon as *Extra config* has a pool line (`kryptex`, `zpool` or `pool`),
the coins come from there and the flight sheet's pool and wallet are not used.

## Extra config

One setting per line (or separated by `;`), `#` starts a comment. Every line starts with a
word that says what it is, followed by `key=value` options:

| Line | What it sets |
|---|---|
| `kryptex wallet=krxXXXX coins=PRL,RVN,ERG` | Kryptex coins, on one account |
| `zpool wallet=YOUR_ADDRESS pay=RVN` | every [zpool](#zpool-many-algos-one-payout-address) algo, paid in one currency |
| `pool coin=FIRO algo=firopow url=... wallet=... fee=0.9` | a coin on any other pool |
| `coin QUANTUS miner=forge` | options for one coin of the lines above |
| `option power_cost=0.15 autotune=on unit=eur ...` | general options (set `power_cost` if you pay for electricity) |
| `oc kawpow core=100 mem=2000 pl=280` | OC for an algo (or several: `oc etchash,ethash ...`) |

An example, mining on Kryptex with the account `krxXXXX` (OC values are only examples: use
the ones of your cards):

```
# pools and coins
kryptex wallet=krxXXXX coins=PRL, RVN, XEL, ERG, QUANTUS
pool coin=FIRO algo=firopow url=stratum+tcp://pool.woolypooly.com:3104 wallet=YOUR_FIRO_WALLET.%WORKER_NAME% fee=0.9
#zpool wallet=RYOUR_RVN_ADDRESS pay=RVN

# exceptions for one coin
coin QUANTUS miner=forge

# options: profits in euros per month, electricity at 0.20 €/kWh deducted,
# switch only for a 5 % lead held 30 min, the ranking as a HiveOS message every day at 8:00
option unit=eur period=month power_cost=0.20
option threshold=5 confirm=30 hold=60
option notify_daily=08:00 notify_close=5

# OC per algorithm (one value per GPU where they differ)
oc pearlhash core=180 core_lock=1875,1875,1860,1890 mem_lock=810 pl=280
oc kawpow core=100 mem=2000 pl=300
oc etchash,ethash core=1100 mem=1600 pl=280
oc firopow core=100 mem=2000 pl=280
```

Here RVN mines KawPow with the `oc kawpow` OC and FIRO uses the `oc firopow` line. Benchmark
the new coins once from the shell (`hs --bench ERG`, see [Benchmarks](#benchmarks)) so they can be
compared. A line hiveswitch does not know (the syntax before 1.1.0, say) is skipped with a
warning in the log and a HiveOS message.

### Pools and coins

- **`kryptex wallet= coins= [fee=]`** — the Kryptex coins hiveswitch knows: `PRL` and `QUANTUS`
  (KRig over TLS), `RVN`, `ETC`, `XEL`, `NEXA`, `ALPH`, `QUAI`, `ERG`, `CFX`, `ETHW`. Their algo,
  pool, backup pools (global and US hosts), miner and pool fee are set for you. The fee is
  Kryptex's for the default payout mode (PPS+ or PROP): 3 % for PRL, QUANTUS and NEXA, 2 % for
  ALPH, 1 % for the others. `fee=` replaces it for every coin of the line, `coin X fee=` for one; another account is another `kryptex` line. A bare account
  (`krxXXXX`) gets `/<rig name>` added, so the pool shows each rig.
- **`QUAI`** is paid by Kryptex only to your own QUAI wallet (no auto-convert, a `krx...`
  account gets "Invalid login"): `kryptex wallet=YOUR_QUAI_ADDRESS coins=QUAI`. With a Kryptex
  account it is skipped with a warning. Kryptex pays QUAI from 100 QUAI, two weeks after the
  blocks are mined.
- **`zpool wallet= pay= [region=eu|na|sea|jp] [algos=kawpow,firopow]`** — see
  [zpool](#zpool-many-algos-one-payout-address).
- **`pool coin= algo= url= wallet= [fee=] [pass=]`** — any other pool. `%WORKER_NAME%` is
  replaced by the rig name; write the worker yourself (`WALLET.%WORKER_NAME%`), pool formats
  differ. The algo is one of the [table](#supported-miners-and-algorithms).
- A coin can be on one pool line only.

Coin options, on a `pool` line or a `coin TICKER` line:

| Option | |
|---|---|
| `fee=1` | pool fee %, used to compare coins |
| `miner=srbminer` | miner to use (`krig`, `srbminer`, `rigel`, `lolminer`, `forge`), instead of the automatic choice |
| `miner_fee=1.5` | miner developer fee %, by default the miner's published fee |
| `core=` `core_lock=` `mem=` `mem_lock=` `pl=` | the coin's own OC, see [Overclocking](#overclocking-per-algorithm-nvidia) |
| `hashrate=120MH` | start value (a benchmark measures it) |
| `backup=URL1,URL2` | backup pools (Kryptex coins have theirs) |
| `wtm=Name` | WhatToMine coin name if the ticker is ambiguous |
| `args="--extra miner args"` | added to the miner's command line |
| `pass=x` | pool password (`pool` line only) |

A measured hashrate belongs to its miner: when a coin changes miner (`coin QUANTUS
miner=forge`, say), it is measured again. Coins whose WhatToMine data is flagged *lagging*
(stale) are skipped until it recovers.

### Options

On one or several `option` lines:

| Option | |
|---|---|
| `unit=usd` | currency of the profits shown (HiveOS line, messages, `/profit`): `usd` (default), `eur`, `gbp`, `chf`, `cad`, `aud`, `btc` or `sat`. With a currency, the BTC price is taken in it |
| `period=d` | profits per hour, day (default), week or month (30 days): `h`, `d`, `w`, `m` |
| `power_cost=0.15` | **set it if you pay for electricity**: price per kWh, in the currency of `unit`. The GPUs' draw on each coin is deducted from its profit (see [Profit ranking](#profit-ranking)), and the automatic OC tuning aims at the profit after electricity. Not set: electricity counts as free |
| `threshold=5` `confirm=30` `hold=60` | switch only if the best coin leads by `threshold` % for `confirm` minutes, and never before `hold` minutes on a coin |
| `force=RVN` | always mine this coin (to test it) |
| `ban=ZP-FIROPOW,XEL` | never mine nor benchmark these coins (names as in `hs --bench-status`, which still lists them as banned; zpool algos are `ZP-ALGO`) |
| `autotune=on` | tune the OC by itself, see [Automatic OC tuning](#automatic-oc-tuning): `off` (default) or `on`; `perf` or `eco` force the goal |
| `autobench=new` | automatic benchmarks: `off`, `new` (default), `on`, `full`, see [Benchmarks](#benchmarks) |
| `notify_daily=08:00` `notify_close=5` | HiveOS messages, see [HiveOS messages](#hiveos-messages) |
| `notify_top=off` `notify_switch=off` `notify_new=off` `notify_bench=off` `notify=off` | turn messages off (`notify=off`: all four) |
| `auto_update=off` `auto_update=6h` | stay on the installed version, or check for a new one at another interval than once a day (`12h`, `2d`...; at least `1h`) |
| `verthash_dat=/home/user/verthash.dat` | enables Verthash (zpool `ZP-VERTHASH`, or a `pool` line with `algo=verthash`): its data file, passed to SRBMiner. Verthash is not supported without it. The file (over 1 GB) is made once with [VerthashMiner](https://github.com/CryptoGraphics/VerthashMiner) `--gen-verthash-data verthash.dat` or [cpuminer-opt](https://github.com/JayDDee/cpuminer-opt/blob/master/verthash-help.txt) `--algo verthash --verify`, and can be copied from another computer |

An option this version does not know (one of a newer version) is skipped with a warning in the
log and a HiveOS message; the other options of the line still apply and the rig keeps mining.

<details><summary>JSON form (also accepted)</summary>

If *Extra config* starts with `{`, it is read as JSON (coins without `url` take the flight
sheet's pool and wallet):

```json
{"coins": {"PRL": {"pool_fee_pct": 1},
           "EPIC": {"algo": "progpow_epic", "url": "stratum+tcp://epic.example-pool.com:4000",
                    "user": "YOUR_EPIC_WALLET.%WORKER_NAME%", "backup_urls": [], "extra_args": []}},
 "oc": {"kawpow": {"core_offset": 100, "mem_offset": 2000, "pl": 300}},
 "switch": {"threshold_pct": 5, "confirm_minutes": 30, "min_hold_minutes": 60},
 "display": {"unit": "eur", "period": "d"},
 "notify": {"top": true, "switch": true, "new_coin": true, "bench": true, "close": 5, "daily": "08:00"},
 "auto_update": true}
```
</details>

## Commands

Every hiveswitch command, in one place. All from the rig's shell (Hive Shell, SSH, or the command box of the HiveOS web page), while
hiveswitch runs. hiveswitch installs two commands when it starts (since 1.1.6): `hiveswitch`
and its short name `hs` (`hs` is left alone if the rig already has another command of that
name). Both stand for `python3 /hive/miners/custom/hiveswitch/hiveswitch.py`, which works too.

**See what it does**

| Command | Shows |
|---|---|
| `hs` | the list of commands |
| `hs --log` | the log, live (Ctrl+C to quit): switches, benchmarks, failovers, errors; `hs --log 500` starts further back |
| `hs --profit` | the profit ranking of your coins in $/day (or `unit`/`period`), and the day averages of the coin mined |
| `hs --history [COIN]` | profitability history of a coin (default: the coin mined): day averages over 7 days, every hour of the last 48 h |
| `hs --oc` | the OC of every algo: where it comes from (`oc` line, `tuned`, `flight sheet`, `stock`), its values per GPU, when it was tuned, and the automatic step backs after GPU errors; then what each GPU really runs at now (core and memory clock, power and limit, temperature, fan), which the HiveOS dashboard's OC columns do not show |
| `hs --status` | full state (JSON): coin mined, measured hashrates, switch history, pools in use, fee |
| `hs --hiveos` | the stats sent to HiveOS (JSON) |
| `hs --rank` | the ranking computed once, from the current config |

For scripts, the same answers come from the local API on port 40210 (`/profit`, `/status`,
`/hiveos`, `/history?coin=PRL`, `/oc?json=1`, `/bench/status`, `/tune/report`).

**Benchmarks** (see [Benchmarks](#benchmarks))

| Command | Does |
|---|---|
| `hs --bench RVN` | benchmark one coin now (about 5 min, on your pool) |
| `hs --bench` | benchmark every coin, one after the other |
| `hs --bench-status` | every coin by profit, highest first: algo, OC used (`coin` or `algo` line, `flight sheet`, `tuned`, `none`), hashrate, profit, last benchmark, next benchmark (and why) |

**OC tuning** (see [Automatic OC tuning](#automatic-oc-tuning))

| Command | Does |
|---|---|
| `hs --tune PRL --what auto` | find what PRL's algo needs and tune it (power limit: the OC's, else the GPUs' default); the result is used at once if no `oc` line covers the algo |
| `... --from stock` | start from the stock clocks (no offset, no lock) instead of the coin's OC |
| `... --goal perf` / `--goal eco` | with `--what auto`: force the goal (default: profit after electricity when `power_cost` is set, else hashrate) |
| `hs --tune PRL --pl 280` | tune the core clock of each GPU for PRL's algo, power limit 280 W (required) |
| `... --what mem` | tune the memory clock instead of the core |
| `... --keep 0` | leave GPU 0 at its starting clock while the others are tuned |
| `... --step 30 --minutes 5 --validate 60` | step in MHz (core: multiple of 15), minutes per step, minutes of the final validation |
| `hs --tune-status` | the tuning report, during and after: profile, result per GPU, the last 3 steps newest first (fits in `watch -n 30 hs --tune-status`); `--all` for every step |
| `hs --tune-stop` | stop the tuning, your config OC is put back |

**Miner** (HiveOS commands)

| Command | Does |
|---|---|
| `miner restart` | restart hiveswitch (applies a new Extra config) |
| `miner stop` / `miner start` | stop / start mining |

## zpool: many algos, one payout address

[zpool.ca](https://www.zpool.ca) mines the most profitable coin of each algorithm and pays
in the currency you choose, with no account: the payout address is the username. BTC, LTC,
DASH, DGB, FLUX and RVN are guaranteed payouts (BTC daily above 0.00075; others every 4 h above
0.05); mining KawPow paid in RVN is credited 1:1 (zpool "Direct Earn"). Pool fee: 1 %.
One line in *Extra config* adds all its algos that a supported miner can mine:

```
zpool wallet=RYOUR_RVN_ADDRESS pay=RVN
```

- Each algo becomes a coin named `ZP-<ALGO>` (`ZP-KAWPOW`, `ZP-FIROPOW`, ...), benchmarked and
  compared with your other coins like any coin.
- Profitability comes from zpool's own estimate (`/api/status`, last 24 h, minus its fee),
  not from WhatToMine.
- `region=` (default `eu`) and `algos=` (limit the list); `oc ALGO ...` lines apply as usual.

## Overclocking per algorithm (NVIDIA)

HiveOS only applies the OC of the flight sheet's algo: it does not know that
hiveswitch mines another one. A memory-heavy algo like KawPow on a Pearl OC
(memory locked at 810 MHz) runs about 15 times slower.

Give the OC once for every coin of an algo, with the same values as in the HiveOS overclocking
form, or for one coin (`coin RVN core=100 mem=2000 pl=300`):

```
oc kawpow core=100 mem=2000 pl=300
```

Two miners can need different clocks for the same algo (power drawn, memory use). Add `miner=`
for an OC used with that miner only; it wins over the line without `miner=`:

```
oc pearlhash core=180 core_lock=1860,1875 mem_lock=810 pl=300
oc pearlhash miner=forge core=150 core_lock=1875 mem_lock=810 pl=300
```

Fields: `core` (offset), `core_lock`, `mem` (offset), `mem_lock` (MHz), `pl` (W).
As in HiveOS, a `core` value of 500 or more is a locked clock (`core=1100` = `core_lock=1100`),
so the values of a HiveOS OC template can be copied as they are.
One value for all GPUs, or one per GPU separated by commas (`core=100,0,150`), like in
HiveOS. A missing field goes back to the driver default (no offset, no lock,
default power limit).

- hiveswitch applies it with HiveOS `nvtool` just before starting the miner, and
  puts the flight sheet's OC (`/hive-config/nvidia-oc.conf`) back for the flight sheet's
  algo and when the miner stops (a dev fee slot keeps the OC of the coin you mine).
- Another algo without an `oc` line runs at stock clocks (no offset, no lock) with the
  flight sheet's power limit: the flight sheet's OC is tuned for its own algo.
- A coin's own OC (`coin` line) wins over its algo's `oc` line.
- Measured hashrates are tied to the applied OC values: change an algo's OC and the old
  measurements of its coins are ignored. The coin being mined needs no benchmark: it keeps
  running after `miner restart` and is measured again while it mines (its new hashrate counts
  after 30 min; it is not switched away meanwhile). Other coins of that algo are benchmarked
  again (`autobench`, or `hs --bench COIN`). Moving the flight sheet OC into an `oc` line with the
  same values keeps the measurements.
- If the miner stops hashing or exits after an NVIDIA driver error (`Xid` in `dmesg`, typically
  a too high core clock), hiveswitch says so in the log and in a HiveOS message naming the GPU
  that caused it (`GPU error on GPU0 ... Xid 109 on 03:00 (GPU0); Xid 31 on 3 other GPUs follows
  from it`; HiveOS itself does not report it) and restarts the miner at once
  on the same pool (a GPU error is not a pool failure). At most one such message every 5 min.
  Lower the OC of that algo (or of that GPU); reboot the rig if the hashrate does not come back.
- HiveOS applies its own OC at once whenever you change it in the flight sheet; when the
  running coin uses an `oc` line, hiveswitch puts that OC back within seconds. To try OC
  values for such a coin, change its `oc` line, not the flight sheet.

### Automatic OC tuning

**Nothing to set but `option autotune=on`** (and `option power_cost` if you pay for
electricity). hiveswitch then tunes, once per algo and miner, the coins that earn at least 70 % of the
best one and run with no OC at all (no `oc` or `coin` line, no OC in the flight sheet for
their algo), best first, on your pool. An algo with an OC of yours is never touched.

- **Goal**: with `power_cost` set, the most profit after electricity; without it, the most
  hashrate. (`autotune=perf` or `autotune=eco` forces one; `eco` without `power_cost`: the most
  hashrate per watt.)
- **The result is used at once** for the algo (`tuned` in the OC column of `hs --bench-status`), and
  the hashrate and power measured with it go straight into the profit ranking.
- **Self-correcting**: a GPU error (`Xid`) while mining with a tuned OC sets that GPU one step
  back on the clock the tuning raised, and restarts the miner. After 3 of them the tuned OC of
  the algo is dropped (no OC for it, not tuned again) and a HiveOS message tells you.
- A tuning mines the coin for its whole length (about 1 to 3 hours) instead of the best one:
  that is why only the coins close to the top are tuned.

The same by hand, for one coin: `hs --tune PRL --what auto` (`hs`: see [Commands](#commands); `--goal perf` or `--goal eco` to
force the goal; `--from stock` to start from the stock clocks instead of the coin's OC, as if it
had never been tuned). `--pl` is optional there: the OC's own power limit, else the GPUs' default one.
It runs:

1. a **probe** of 3 steps: the starting OC, the core 60 MHz higher, the memory faster
   (unlocked, or +500 MHz offset). It tells what the algo needs: the core clock, the memory
   clock, both, or neither (power bound). A clock matters when it gives 1 % or more.
2. when the algo does not need the memory and the power limit holds the GPUs back (or with the
   profit after electricity as goal): **lock the memory low**, trying each memory clock the
   driver supports below the stock one (read from `nvidia-smi -q -d SUPPORTED_CLOCKS`; on a 3080:
   9251, 5001, 810 MHz) and keeping the best one per GPU. The watts the memory no longer uses go
   to the core: on a 3080 at 280 W, Pearl gets about 12 % more with the memory at 810 MHz.
3. **raise** the clocks that matter (the one that helps most first), each GPU on its own, with
   **decreasing steps**: core +30 MHz, memory offset +200 MHz while each step pays; after a step
   that fails or brings nothing, half the step from the last good value (core 15 MHz, memory
   100 MHz). There is no step cap: a GPU climbs until it fails at the small step (it then keeps
   one small step below its last stable value), stops gaining, reaches the driver's highest core
   clock, or reaches **75 C** (from 70 C it climbs by small steps only).
4. **lower the core** (locked, 30 then 15 MHz per step, from the clock it ran at) when the algo
   does not need it, as long as the hashrate stays (0.5 %);
5. with the profit after electricity as goal: **lower the memory** when the algo does not need
   it and was not locked low (offset 200 then 100 MHz per step, never below the stock clock),
   then **lower the power limit** (10 then 5 W per step, from the measured draw);
6. one long **validation** run of the result; a GPU failing there goes one step back.

Each step settles 1 min, then ends as soon as every GPU's hashrate is steady (its median over
the last 30 s within 0.1 % of the 30 s before, after at least 1 min of measure), at most
`--minutes` (3 by default): about 2 min per step instead of 4. The validation always runs whole.
Climbing stops after 4 hours in all, then the validation runs. What a tuning learns about each
card is kept for the next ones: a GPU that reached 65 C climbs by small steps from the start, and
the memory or core offset that failed on another algo is approached by small steps. With the
profit after electricity as goal, every step is judged on it, so a clock that costs more watts
than it brings is not raised.

Looking for a card's limit means going past it now and then. Most errors are harmless (the
miner restarts, the step is undone), but a GPU can also hang until a reboot (`Xid 79`, `119`,
`120` or `154`). The tuning then ends at once with a HiveOS message asking for a reboot; the
other GPUs mine again with your OC. The value that hung that GPU is never tried again: later
tunings stop two small steps below it. A tuning cut short (hiveswitch restarted, rig rebooted)
shows as interrupted in `hs --tune-status`, with the steps it had measured.

An `oc` line in Extra config always wins over a tuned OC: the end message then gives the line to
put in place of yours. A tuned OC is kept per algo and miner; for a coin set to another miner than
the usual one (`coin PRL miner=forge`) the line says it (`oc pearlhash miner=forge ...`): add it,
your line for the other miner stays. A GPU or driver change forgets the tuned OCs and what was learned.
`hs --tune-status` shows the profile found (`the algo needs the memory clock (core +0.2 %, memory
+6.1 %)`) and each stage.

**Manual tuning.** hiveswitch can look for the highest stable clock of each GPU for one coin's
algo, while mining that coin on your pool. In Hive shell:

```
hs --tune PRL --pl 280
```

- `--pl` (W) is required (except with `--what auto`): the power limit used during the whole tuning, never raised.
- It starts from the OC the coin uses now (its `oc` line, or the flight sheet OC) and raises
  the core clock of every GPU by 15 MHz per step (the locked clock if there is one, else the
  offset). `--what mem` tunes the memory clock instead (25 MHz on a lock, 100 on an offset).
- `--step` (MHz) sets the step (on the core a multiple of 15: NVIDIA core clocks move by
  15 MHz), `--minutes` the measure time of each step (default 3, plus 1 min to settle),
  `--validate` the final run in minutes (default 30). For example
  `hs --tune PRL --pl 280 --step 30 --minutes 5 --validate 60`.
- A GPU stops climbing when it fails (NVIDIA driver error `Xid`, no hashrate), when its
  hashrate no longer rises (power or temperature limit), or after 10 steps. After a failure
  it keeps **one step below** its last stable clock, as a safety margin.
- The final values then run for the validation time. A GPU failing there goes one more step down.
- Rejected shares fail a step only from 3 in the step and more than 2 % of its shares: miners
  count the pool's stale shares as rejected, and one or two of them are normal. With KRig,
  SRBMiner and Rigel this is judged GPU by GPU from the miner's own counters, and one share the
  GPU computed wrong (SRBMiner "compute error", Rigel "invalid") fails that GPU's step at once:
  an unstable memory clock shows there before it crashes. lolMiner and ForgeMiner give no
  per-GPU counters: the rig's total is used.
- `--keep 0` (GPU indexes, e.g. `0,2`, in nvidia-smi order) leaves those GPUs at their starting
  value the whole time: for a card you know is unstable higher. A GPU error on it is reported,
  it is never lowered.
- Expect GPU errors during tuning: that is how the limit is found. The miner is restarted
  after each one. If the hashrate does not come back after a GPU error, tuning stops and asks
  for a reboot.
- The locked clocks are read back (nvtool) after each change and every 2 min; a GPU that lost
  its lock gets it again, and the log and the report say so.
- At the end, the log and a HiveOS message give the line to put in Extra config, one value
  per GPU, for example `oc pearlhash core=180 core_lock=1890,1905,1875,1920 mem_lock=810 pl=280`.
  hiveswitch does not change your config itself.
- No coin switch, benchmark or dev fee slot during tuning (the fee slot comes after).
- Follow it with `hs --tune-status`, stop it with `hs --tune-stop`: the OC of your config is put back.
- `hs --tune-status` prints the full report, during and after the tuning (kept until the next
  one, across restarts): settings, start and final clock and hashrate of each GPU with the
  reason it stopped, and every step with the clock set and the real clock, hashrate, power and
  temperature of each GPU, and the GPU errors.

## Benchmarks

A benchmark mines a coin **on your own pool and wallet** (nothing is lost), waits until
the hashrate is stable (at least 45 s and a steady minute, at most 4 min: DAG algos take
longer), measures it for 3 min (median), then goes back to the previous coin. About 5 min
in all. When it ends, a HiveOS message gives the result with the profit at the check that
follows: `hiveswitch: benchmark QUANTUS = 417.00 MH/s, 1052 W, 6.00$/day, #2 of 9 (top PRL
7.92$/day)` (a failure is reported too). The coin being mined is also measured
continuously while it runs. A coin with no hashrate (measured or `hashrate=`) is left out of
the profitability comparison.

**From the shell** (Hive Shell or SSH), like the OC tuning:

```bash
hs --bench RVN   # one coin
hs --bench       # every coin, one after the other
hs --bench-status
```

A benchmark starts within a few seconds (after a running dev fee slot, if any); watch it
with `hs --log`. `hs --bench-status` lists every coin, the
most profitable first: algo, measured hashrate, profit, last benchmark, and when (and why) it
will be benchmarked again.

**Automatic benchmarks**: `option autobench=...` in *Extra config*, from the most discreet to the most precise:

| Setting | Benchmarks |
|---|---|
| `autobench=off` | none: `hs --bench COIN` when you want |
| `autobench=new` (default) | coins with no valid measurement only: a new coin, a coin whose OC changed, every coin when the GPUs or the NVIDIA driver change (not when a GPU is missing because it hung) |
| `autobench=on` | as `new`, plus coins earning at least half of the top coin, measured again after 30 days (a coin far behind does not need a fresh measurement) |
| `autobench=full` | as `new`, plus every coin measured again after 7 days |

- One coin at a time, once the current coin has run 10 minutes; never during an OC tuning.
- A failed benchmark (no hashrate: GPU not supported, pool down) is retried after 24 h.
  When the pool cannot be reached at all (network down), the benchmark is not started, or not
  counted as a failure, and is tried again in 1 h.
  After 3 failures in a row the coin is **autobanned**: neither mined nor benchmarked, shown
  as `autobanned` in `hs --bench-status`. Only a manual `hs --bench COIN` that works lifts it (or a new
  pool or wallet for that coin).
- The log, the HiveOS message and `hs --bench-status` give the miner's own error line when it
  printed one (e.g. `GPU0 not enough memory for epoch 1207 [firopow]`). A coin the GPUs lack
  memory for is autobanned at its first failure: a retry would fail the same way until the GPUs
  change. To drop a coin from the list yourself, `option ban=ZP-FIROPOW`.

## Profit ranking

Every 5 minutes hiveswitch computes each coin's profit per day: your measured
hashrate × WhatToMine (or zpool) data, minus the pool fee and the miner's developer fee, in BTC and in $ (BTC price
from Coinbase, CoinGecko as backup; the developer fee is not deducted). `option unit=eur` (or `gbp`,
`chf`, `cad`, `aud`) shows it in that currency instead, `unit=btc` or `unit=sat` in bitcoin;
`period=h|w|m` per hour, week or month (30 days) instead of per day. Then:

- **Rejected shares**: hiveswitch counts the accepted and rejected shares of each coin while
  mining it (the last ~1000 shares, from 30 shares on) and deducts the rejected part.
- **Electricity**, with `power_cost=0.15` ($/kWh, or in the currency of `unit`): the GPUs' draw on each coin, read with
  nvidia-smi while mining it and during its benchmark, × 24 h × the price, is deducted.
  A coin not measured yet counts with the average draw of the others (shown `~`). Only the
  GPUs count: the rest of the rig draws the same whatever the coin. A coin can end up
  below zero; switching then compares the losses the same way.

- The HiveOS miner line stays short (so the app still shows the total hashrate): the coin
  mined and its profit, `1.0.0 PRL 8.01$/d`, or the most profitable coin when it is another
  one, `1.0.0 XEL bench (top PRL 8.01$/d)`, or `1.0.0 PRL measuring 12/30` while the coin mined
  is measured again after an OC or miner change (samples taken of the 30 needed, one a minute,
  none in the 5 min after a start). During an OC tuning it shows the stage and step:
  `1.0.0 PRL tune raise core #7`, `1.0.0 PRL tune raise core fine #9` (every GPU still climbing
  is at the small step: the stage is near its end), `1.0.0 PRL tune validate 12/30m`. The miner
  used is in the log.
- HiveOS messages tell when the top coin changes, when a coin not in your config would earn well, and
  more: see [HiveOS messages](#hiveos-messages).
- The full ranking, from Hive Shell:

```
hs --profit
```
```
hiveswitch 1.0.0 - mining PRL - checked 22:51 - BTC 95432$
#1 PRL 9.21$/day (0.00009651 BTC/day) Hash: 503.10 TH/s, rejected 0.4 %, 1080 W (-3.89$)  <- mining
#2 RVN -2.79$/day (-130%) (-0.00002924 BTC/day) Hash: 181.20 MH/s, rejected 1.1 %, 1010 W (-3.64$)
#3 ETC -3.57$/day (-139%) (-0.00003736 BTC/day) Hash: 369.26 MH/s, ~1045 W (-3.76$)
Not compared (no hashrate yet, or no profitability data): QUAI, ERG
```

- Profitability history: hiveswitch keeps one point per hour for 7 days (every coin ranked,
  BTC price, coin mined), in `state.json`, so trends survive restarts. `/profit` adds the day
  averages of the coin mined; every hour of the last 48 h with:

```
hs --history        # coin mined
hs --history XEL    # another coin
```
```
PRL profitability, day averages (BTC/day at your hashrate; $ at each hour's BTC price):
  2026-12-02  7.99$/day  0.00013400 BTC/day  (24 h)
  2026-12-03  7.81$/day  0.00013150 BTC/day  (24 h)  -1.9 % vs day before
```

### HiveOS messages

hiveswitch sends these messages to the HiveOS dashboard. Choose them on an `option` line in
*Extra config*, e.g. `option notify_daily=08:00 notify_close=5`, or `option notify=off notify_daily=08:00`
(only the daily ranking). GPU errors and pool failures are always reported.

| Option | Default | Message |
|---|---|---|
| `notify_top=on` | on | another coin becomes the most profitable: `hiveswitch: top coin RVN 9.20$/day (was PRL 7.90$/day)`. Once, and only when it leads by the switch `threshold` (no message for coins swapping places by a hair). |
| `notify_switch=on` | on | hiveswitch switches coin: `hiveswitch: PRL -> RVN (...)`. |
| `notify_new=on` | on | a coin not in your config that would earn well on your rig (see below): `hiveswitch: not in your config, would be in the top 10 of your coins (estimate with your hashrate): #2 CLORE ~5.80€/day (kawpow, your RVN hashrate)`. Once per coin, again after 30 days if it is still there. `/profit` lists them too. |
| `notify_bench=on` | on | a benchmark ended, with its result (see [Benchmarks](#benchmarks)). |
| `notify_close=5` | off | the second coin comes within 5 % of the top coin: `hiveswitch: QUANTUS is 4.0 % behind PRL (6.75$/day vs 7.03$/day)`. Once per pair of coins, again after the gap went back over twice that. |
| `notify_daily=08:00` | off | the ranking once a day at that time (the rig's clock; not sent if hiveswitch starts more than 3 h later): `hiveswitch daily: mining PRL 7.03$/day (last 24 h: 7.10$/day) \| #1 PRL 7.03$/day, #2 QUANTUS 6.54$/day (-7%), ...`. *last 24 h* is what the coins mined earned, hour by hour. |

The amounts follow `unit` and `period`.

**Coins not in your config.** hiveswitch reads every coin of WhatToMine. When you already mine
its algorithm (a coin of your config with a measured hashrate, or `hashrate=`), it estimates
what that coin would earn **with your hashrate** (and your GPUs' draw with `power_cost`, a 1 %
pool fee assumed) and ranks it with your coins: it is listed when it would be in your top 10,
wherever WhatToMine ranks it. A coin of an algorithm you have never measured cannot be estimated
for your cards: it is listed when it is in WhatToMine's own top 10 (computed for WhatToMine's
reference rig); add it with a pool and wallet, then `hs --bench` it to see what it earns on your
rig. Only coins with a supported miner are announced.

## Pool failover

hiveswitch watches the miner. The pool is considered down when there is
**no hashrate for 4 minutes**, **no new accepted share for 20 minutes** while
hashing, or the miner **exits 3 times in 10 minutes**. It then restarts the miner
on the next pool of the coin, and logs it (plus a HiveOS message).

- On a backup pool, it tries the main pool again after 30 min (then 1 h, 2 h, 4 h
  while the main pool keeps failing).
- If every pool failed, it keeps trying them in turn every 10 min.
- **Kryptex pools get backups automatically**: for `prl-eu.kryptex.network:8048`,
  the backups are `prl.kryptex.network:8048` (global) and `prl-us.kryptex.network:8048`.
- Other pools: add `backup=stratum+ssl://backup.pool:4444` to the `pool` line
  (same wallet and password). `backup=none` disables backups.

`hs --status` shows each coin's pools and the one in use.

## Auto-update

The installation URL above never changes. hiveswitch then updates itself:

- when the miner starts and once a day (or at the interval of `option auto_update=6h`), it asks GitHub for the latest release of
  `Niko-F/hiveswitch` (pre-releases are ignored);
- if it is newer, it downloads `hiveswitch-<version>.tar.gz`, checks its SHA-256
  against the one published by GitHub (`sha256 OK` in the log), replaces its own files
  (your flight sheet settings are kept), deletes the archives of older versions and
  restarts the miner;
- it never downgrades, and does not retry a failed update for 6 hours.

To stay on the installed version, add a line `option auto_update=off` to *Extra config*. To pin a version entirely, use its versioned URL instead,
e.g. `https://github.com/Niko-F/hiveswitch/releases/download/v1.0.0/hiveswitch-1.0.0.tar.gz`.

## Files on the rig

- `/hive/miners/custom/hiveswitch/` — the package (replaced on update)
- `/hive/miners/custom/hiveswitch-data/` — downloaded miners and `state.json` (measured
  hashrates, switch and profitability history, last OC tuning)
- `/var/log/miner/custom/hiveswitch.log` — the log

## Build

```bash
bash build.sh   # -> dist/hiveswitch-<version>.tar.gz and dist/hiveswitch.tar.gz
```

Attach **both** archives to a GitHub release (not a pre-release): the fixed name
serves new installs, the versioned one the auto-update.

## Developer fee

hiveswitch mines 1 % of the time for the developer, in a short slot every 2 hours (about
72 s), to support the project. Slots are written to the log and shown in `/status`.
Each rig mines the fee under an anonymous worker name (`hsf` and 8 random characters, shown
in the log and `/status`), never its rig name or wallet.
The slot mines the same coin as you, with the same miner and server, when it can: a Kryptex
coin (on the developer's Kryptex account) or a zpool algo (paid in BTC to the developer).
The slot never switches you to another algo: on other coins (other pools, and QUAI on Kryptex,
which pays only to a QUAI wallet) there is no fee slot. The log lists these coins at start.

## License

MIT
