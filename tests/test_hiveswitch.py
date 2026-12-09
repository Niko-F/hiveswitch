import os
import sys
import json
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "hiveswitch"))
import hiveswitch as hs  # noqa: E402

# never send a real HiveOS message from the tests (they also run on rigs, where `message` exists)
hs.hive_message = lambda *a, **k: None
# nor connect to a real pool (the network-down tests set it to False)
real_pool_reachable = hs.pool_reachable
hs.pool_reachable = lambda url, timeout=5: True


class ParseHashrate(unittest.TestCase):
    def test_units(self):
        self.assertEqual(hs.parse_hashrate("520 TH/s"), 520e12)
        self.assertEqual(hs.parse_hashrate("1.5GH"), 1.5e9)
        self.assertEqual(hs.parse_hashrate("800 kH/s"), 800e3)
        self.assertEqual(hs.parse_hashrate("42"), 42.0)
        self.assertEqual(hs.parse_hashrate("130T"), 130e12)

    def test_invalid(self):
        for bad in ("", "abc", "12 XH/s", "-5 MH"):
            with self.assertRaises(ValueError):
                hs.parse_hashrate(bad)


class DailyRevenue(unittest.TestCase):
    def test_formula(self):
        coin = {"nethash": 1e9, "block_time": "60", "block_reward": 10, "exchange_rate": 0.001}
        coins_day, btc_day = hs.daily_revenue(coin, 1e8, fee_pct=0)
        # 10% of network, 1440 blocks/day, 10 coins each
        self.assertAlmostEqual(coins_day, 1440.0)
        self.assertAlmostEqual(btc_day, 1.44)
        coins_day, _ = hs.daily_revenue(coin, 1e8, fee_pct=1)
        self.assertAlmostEqual(coins_day, 1425.6)

    def test_bad_data(self):
        self.assertIsNone(hs.daily_revenue({"nethash": 0, "block_time": 60, "block_reward": 1,
                                            "exchange_rate": 1}, 1))
        self.assertIsNone(hs.daily_revenue({}, 1))


class Decide(unittest.TestCase):
    T, C, H = 5.0, 30, 60  # threshold %, confirm min, hold min

    def d(self, cur, rev, state, now):
        return hs.decide(cur, rev, state, now, self.T, self.C, self.H)

    def test_unmanaged_and_missing(self):
        self.assertEqual(self.d(None, {"A": 1, "B": 2}, {}, 0)[0], "B")
        self.assertIsNone(self.d("A", {}, {}, 0)[0])
        self.assertIsNone(self.d("A", {"B": 1}, {}, 0)[0])

    def test_already_best_clears_candidate(self):
        st = {"candidate": "B", "candidate_since": 0}
        self.assertIsNone(self.d("A", {"A": 2, "B": 1}, st, 0)[0])
        self.assertNotIn("candidate", st)

    def test_below_threshold(self):
        self.assertIsNone(self.d("A", {"A": 1.0, "B": 1.04}, {}, 0)[0])

    def test_confirm_then_switch(self):
        st = {}
        rev = {"A": 1.0, "B": 1.2}
        self.assertIsNone(self.d("A", rev, st, 0)[0])
        self.assertEqual(st["candidate"], "B")
        self.assertIsNone(self.d("A", rev, st, 29 * 60)[0])
        self.assertEqual(self.d("A", rev, st, 30 * 60)[0], "B")

    def test_candidate_change_restarts_timer(self):
        st = {}
        self.d("A", {"A": 1.0, "B": 1.2, "C": 1.1}, st, 0)
        self.d("A", {"A": 1.0, "B": 1.1, "C": 1.2}, st, 20 * 60)
        self.assertEqual(st["candidate"], "C")
        self.assertIsNone(self.d("A", {"A": 1.0, "C": 1.2}, st, 40 * 60)[0])
        self.assertEqual(self.d("A", {"A": 1.0, "C": 1.2}, st, 50 * 60)[0], "C")

    def test_min_hold(self):
        st = {"last_switch": 0}
        rev = {"A": 1.0, "B": 1.5}
        self.d("A", rev, st, 0)
        self.assertIsNone(self.d("A", rev, st, 45 * 60)[0])  # confirmed but holding
        self.assertEqual(self.d("A", rev, st, 60 * 60)[0], "B")

    def test_zero_current_revenue(self):
        st = {}
        self.d("A", {"A": 0.0, "B": 1.0}, st, 0)
        self.assertEqual(self.d("A", {"A": 0.0, "B": 1.0}, st, 30 * 60)[0], "B")


class BuildCoins(unittest.TestCase):
    def test_from_flight_sheet(self):
        cfg = {"flight_sheet": {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krxABC/Rig2",
                                "pass": "x", "algo": "pearlhash"}, "extra": {}, "meta_coin": "PRL"}
        coins = hs.build_coins(cfg, "Rig2")
        self.assertEqual(list(coins), ["PRL"])
        self.assertEqual(coins["PRL"]["miner"], "krig")
        self.assertIsNone(coins["PRL"]["hashrate_hs"])

    def test_from_extra(self):
        cfg = {"flight_sheet": {}, "meta_coin": None, "extra": {"coins": {
            "prl": {"algo": "pearlhash", "url": "u", "user": "krx/%WORKER_NAME%", "hashrate": "520TH"}}}}
        c = hs.build_coins(cfg, "Rig2")["PRL"]
        self.assertEqual(c["user"], "krx/Rig2")
        self.assertEqual(c["hashrate_hs"], 520e12)

    FS = {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krxABC/%WORKER_NAME%", "pass": "x",
          "algo": "pearlhash"}

    def test_extra_inherits_flight_sheet(self):
        cfg = {"flight_sheet": self.FS, "meta_coin": None, "extra": {"coins": {
            "prl": {"pool_fee_pct": 1},
            "epic": {"algo": "progpow_epic", "url": "stratum+tcp://e:1", "user": "ew"}}}}
        coins = hs.build_coins(cfg, "Rig2")
        self.assertEqual(sorted(coins), ["EPIC", "PRL"])
        self.assertEqual(coins["PRL"]["url"], self.FS["url"])
        self.assertEqual(coins["PRL"]["user"], "krxABC/Rig2")
        self.assertEqual(coins["PRL"]["miner"], "krig")
        self.assertEqual(coins["PRL"]["pool_fee_pct"], 1.0)

    def test_extra_adds_flight_sheet_coin(self):
        cfg = {"flight_sheet": self.FS, "meta_coin": "PRL", "extra": {"coins": {
            "epic": {"algo": "progpow_epic", "url": "stratum+tcp://e:1", "user": "ew"}}}}
        coins = hs.build_coins(cfg, "Rig2")
        self.assertEqual(sorted(coins), ["EPIC", "PRL"])
        self.assertEqual(coins["PRL"]["user"], "krxABC/Rig2")

    def test_extra_full_copy_no_duplicate(self):
        # 0.5.0-style config: the flight sheet coin repeated in full in the JSON
        cfg = {"flight_sheet": self.FS, "meta_coin": None, "extra": {"coins": {
            "PRL": {"algo": "pearlhash", "url": self.FS["url"], "user": "krxABC/%WORKER_NAME%", "hashrate": "505TH"}}}}
        self.assertEqual(list(hs.build_coins(cfg, "Rig2")), ["PRL"])

    def test_extra_other_algo_does_not_inherit(self):
        cfg = {"flight_sheet": self.FS, "meta_coin": "PRL", "extra": {"coins": {"EPIC": {"algo": "progpow_epic"}}}}
        with self.assertRaises(hs.HiveSwitchError):
            hs.build_coins(cfg, "Rig2")

    def test_unknown_miner_skips_the_coin(self):
        cfg = {"flight_sheet": self.FS, "meta_coin": "PRL",
               "extra": hs.parse_simple_config("kryptex wallet=krxABC coins=PRL,QUANTUS fee=3; coin QUANTUS miner=newminer")}
        self.assertEqual(sorted(hs.build_coins(cfg, "Rig2")), ["PRL"])  # still mines PRL

    def test_errors(self):
        with self.assertRaises(hs.HiveSwitchError):
            hs.build_coins({"flight_sheet": {"url": "u", "user": "w", "algo": "unknownalgo"}, "extra": {}}, None)
        with self.assertRaises(hs.HiveSwitchError):
            hs.build_coins({"flight_sheet": {"url": "", "user": "w", "algo": "pearlhash"}, "extra": {}}, None)


class SrbMiner(unittest.TestCase):
    def test_pool_url(self):
        self.assertEqual(hs.split_pool_url("stratum+ssl://epic.pool:4000"), ("epic.pool:4000", True))
        self.assertEqual(hs.split_pool_url("stratum+tcp://epic.pool:3333"), ("epic.pool:3333", False))
        self.assertEqual(hs.split_pool_url("epic.pool:3333"), ("epic.pool:3333", False))

    def test_args(self):
        job = {"algo": "progpow_epic", "url": "stratum+ssl://p:1", "user": "w.%s" % "rig", "pass": None}
        args = hs.MINERS["srbminer"]["args"](job, 40211)
        self.assertEqual(args[:2], ["--algorithm", "progpow_epic"])
        for a in ("--disable-cpu", "--api-enable", "--tls"):
            self.assertIn(a, args)
        self.assertEqual(args[args.index("--pool") + 1], "p:1")

    def test_parse_stats(self):
        d = {"algorithms": [{"name": "progpow_epic", "hashrate": {"gpu": {"gpu0": 38.9e6, "gpu1": 39.1e6,
                                                                        "total": 78e6}},
                             "shares": {"accepted": 7, "rejected": 1}}],
             "gpu_devices": [{"id": 0, "bus_id": 3}, {"id": 1, "bus_id": 4}]}
        khs, st = hs.parse_srb_stats(d)
        self.assertAlmostEqual(khs, 78000.0)
        self.assertEqual(st["hs"], [38900.0, 39100.0])
        self.assertEqual(st["hs_units"], "khs")
        self.assertEqual(st["bus_numbers"], [3, 4])
        self.assertEqual(st["ar"], [7, 1])

    def test_parse_empty(self):
        khs, st = hs.parse_srb_stats({})
        self.assertEqual(khs, 0)
        self.assertEqual(st["hs"], [])

    def test_algo_selects_miner(self):
        cfg = {"flight_sheet": {}, "meta_coin": None, "extra": {"coins": {
            "EPIC": {"algo": "progpow_epic", "url": "u", "user": "w", "hashrate": "155MH"},
            "PRL": {"algo": "pearlhash", "url": "u", "user": "w", "hashrate": "505TH"},
            "PRLK": {"algo": "pearlhash", "url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "w"}}}}
        coins = hs.build_coins(cfg, "Rig2")
        self.assertEqual(coins["EPIC"]["miner"], "srbminer")
        self.assertEqual(coins["PRL"]["miner"], "srbminer")  # KRig: 3 % minimum fee outside Kryptex
        self.assertEqual(coins["PRLK"]["miner"], "krig")  # 0 % on Kryptex

    def test_krig_quantus(self):
        job = {"algo": "quantus", "url": "stratum+ssl://qtc-eu.kryptex.network:8049", "user": "krx1/w"}
        args = hs.MINERS["krig"]["args"](job, 40211)
        self.assertEqual(args[:2], ["--coin", "quantus"])
        self.assertNotIn("--coin", hs.MINERS["krig"]["args"](dict(job, algo="pearlhash"), 40211))
        self.assertEqual(hs.pick_miner("quantus", job["url"]), "krig")
        self.assertEqual(hs.pick_miner("quantus", "stratum+tcp://de.quantus.herominers.com:1190"), "srbminer")

    def test_measure_belongs_to_its_miner(self):
        d = hs.Daemon.__new__(hs.Daemon)
        d.coins = {"QUANTUS": {"algo": "quantus", "miner": "krig", "hashrate_hs": None}}
        d.oc_matches = lambda stored, key: True
        d.state = {"measured": {"QUANTUS": {"hs": 1.9e9, "n": 99, "w": 680, "miner": "srbminer"}}}
        self.assertIsNone(d.hashrate("QUANTUS"))  # SRBMiner's rate says nothing about KRig's
        self.assertIsNone(d.watts("QUANTUS"))
        d.state["measured"]["QUANTUS"]["miner"] = "krig"
        self.assertEqual(d.hashrate("QUANTUS"), 1.9e9)

    def test_miner_fee(self):
        kx, hero = "stratum+ssl://qtc-eu.kryptex.network:8049", "stratum+ssl://fr.quantus.herominers.com:1155"
        self.assertEqual(hs.miner_fee_pct("krig", "quantus", kx), 0.0)
        self.assertEqual(hs.miner_fee_pct("krig", "pearlhash", hero), 3.0)
        self.assertEqual(hs.miner_fee_pct("srbminer", "quantus", hero), 2.0)
        self.assertEqual(hs.miner_fee_pct("lolminer", "ubqhash", hero), 0.0)  # not published
        self.assertEqual(hs.coin_miner_fee({"miner": "srbminer", "algo": "quantus", "miner_fee_pct": 1.5}), 1.5)
        coins = hs.build_coins({"flight_sheet": {}, "meta_coin": None, "extra": hs.parse_simple_config(
            "pool coin=QUANTUS algo=quantus url=%s wallet=w fee=1 miner_fee=2.5" % hero)}, "w")
        self.assertEqual(coins["QUANTUS"]["miner_fee_pct"], 2.5)
        d = hs.Daemon.__new__(hs.Daemon)
        d.coins = {"Q": {"miner": "srbminer", "algo": "quantus", "url": hero}, "P": {"miner": "krig", "url": kx}}
        d.power_cost, d.state = 0, {"measured": {}}
        d.watts = lambda k: None
        out = d.net_revenues({"Q": 1.0, "P": 1.0})
        self.assertAlmostEqual(out["Q"], 0.98)
        self.assertEqual(out["P"], 1.0)
        line = hs.ranking_lines({"revs": out, "detail": d.rev_detail})[1]
        self.assertIn("miner fee 2 %", line)

    def test_forge(self):
        job = {"algo": "quantus", "url": "stratum+ssl://qtc-eu.kryptex.network:8049", "user": "krx1/Rig2",
               "pass": "x", "extra_args": []}
        self.assertEqual(hs.forge_args(job, 40211), [
            "--algorithm", "quantus", "--pool", "ssl://qtc-eu.kryptex.network:8049", "--wallet", "krx1",
            "--worker", "Rig2", "--password", "x", "--api-bind", "127.0.0.1:40211", "--oc-keep", "--plain"])
        tcp = hs.forge_args(dict(job, url="stratum+tcp://de.pearl.herominers.com:1190", user="bc1q"), 1)
        self.assertEqual(tcp[3], "de.pearl.herominers.com:1190")
        self.assertNotIn("--worker", tcp)
        self.assertEqual(hs.pick_miner("quantus", job["url"]), "krig")  # opt-in: miner=forge only
        self.assertEqual(hs.miner_fee_pct("forge", "quantus", job["url"]), 1.0)
        env = hs.MINERS["forge"]["env"]("/d/forge-2.1.3/ForgeMiner/2.1.3/forge")
        self.assertEqual(env["FORGE_CUBIN"], "/d/forge-2.1.3/ForgeMiner/2.1.3")
        self.assertIn("nvidia-smi", env["FORGE_SMI"])
        # /summary of ForgeMiner 2.1.3 on rig2 (Quantus, Kryptex), history and unused fields left out
        summary = {"accepted": 83, "algorithm": "quantus", "hashrate": 1917333977.0703344,
                   "hashrate_mhs": 1917.3339770703344, "rejected": 0, "stale": 5, "uptime": 927, "power": 692.14,
                   "version": "2.1.3", "gpus": [
                       {"accepted": 19, "gpu": 0, "hashrate": 470977943.86196935, "pci_bus": 3, "stale": 1},
                       {"accepted": 22, "gpu": 1, "hashrate": 481996972.6781299, "pci_bus": 4, "stale": 1},
                       {"accepted": 23, "gpu": 2, "hashrate": 482186529.7266191, "pci_bus": 34, "stale": 2},
                       {"accepted": 19, "gpu": 3, "hashrate": 482172530.80361605, "pci_bus": 35, "stale": 1}]}
        khs, st = hs.parse_forge_stats(summary)
        self.assertAlmostEqual(khs, 1917333.977, places=2)
        self.assertEqual(st["ar"], [83, 5])
        self.assertEqual(st["bus_numbers"], [3, 4, 34, 35])
        self.assertEqual(st["hs"][0], 470977.944)

    def test_strip_ansi(self):
        self.assertEqual(hs.strip_ansi("\x1b[r\x1b[?25h\x1b[0040;1H2026-12-03 15:08:38,428 hiveswitch INFO OC"),
                         "2026-12-03 15:08:38,428 hiveswitch INFO OC")
        self.assertEqual(hs.strip_ansi("\x1b[32m[OK]\x1b[0m Connected"), "[OK] Connected")
        import io
        out = io.StringIO()
        hs.copy_output(io.BytesIO(b"\x1b[1mGPU3  share accepted\x1b[0m\r\n\x1b[?25h\n"), out)
        self.assertEqual(out.getvalue(), "GPU3  share accepted\n")
        import collections
        tail = collections.deque(maxlen=2)
        hs.copy_output(io.BytesIO(b"a\nb\n\x1b[1mc\x1b[0m\n"), io.StringIO(), tail)
        self.assertEqual(list(tail), ["b", "c"])

    def test_miner_error(self):
        # SRBMiner 3.9.2 output on rig2 (FiroPoW on RTX 3080 10 GB), shortened
        lines = ["Connected to firopow.eu.mine.zpool.ca:1326 [firopow]",
                 "GPU2 not enough memory for epoch 1207 [firopow]",
                 "GPU0 not enough memory for epoch 1207 [firopow]",
                 "Hashrate 0.00 H/s 299.0W", "Errors: 0", "GPU0 DEAD ? [0]"]
        self.assertEqual(hs.miner_error(lines), "GPU0 not enough memory for epoch 1207 [firopow]")
        self.assertEqual(hs.miner_error(lines[:1] + lines[3:]), "GPU0 DEAD ? [0]")
        self.assertIsNone(hs.miner_error(["Connected", "Hashrate 0.00 H/s", "0 errors", "Rejected: 0"]))
        self.assertIsNone(hs.miner_error([]))

    def test_legacy_measure_miner(self):
        auto = {"miner_auto": True}
        self.assertEqual(hs.legacy_miner(dict(auto, algo="quantus", miner="krig")), "srbminer")
        self.assertEqual(hs.legacy_miner(dict(auto, algo="pearlhash", miner="srbminer")), "krig")
        self.assertEqual(hs.legacy_miner({"algo": "quantus", "miner": "krig"}), "krig")  # miner= forced
        cfg = {"flight_sheet": {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krx1/w",
                                "algo": "pearlhash"}, "meta_coin": "PRL",
               "extra": hs.parse_simple_config("kryptex wallet=krx1/w coins=PRL,QUANTUS,RVN; coin QUANTUS fee=3")}
        with mock.patch.object(hs, "has_nvidia", return_value=True):
            coins = hs.build_coins(cfg, "w")
        self.assertEqual(hs.legacy_miner(coins["QUANTUS"]), "srbminer")  # rig2: was stamped krig
        self.assertEqual(hs.legacy_miner(coins["PRL"]), "krig")
        self.assertEqual(hs.legacy_miner(coins["RVN"]), coins["RVN"]["miner"])  # table miner before too


class FindWtmCoin(unittest.TestCase):
    W = {"EPIC-ProgPow": {"tag": "EPIC", "algorithm": "ProgPow"},
         "EPIC-RandomX": {"tag": "EPIC", "algorithm": "RandomX"},
         "Pearl": {"tag": "PRL", "algorithm": "Pearl"}}

    def test_lookup(self):
        self.assertEqual(hs.find_wtm_coin(self.W, "PRL", {})["algorithm"], "Pearl")
        self.assertEqual(hs.find_wtm_coin(self.W, "EPIC", {"algo": "progpow_epic"})["algorithm"], "ProgPow")
        self.assertIsNone(hs.find_wtm_coin(self.W, "EPIC", {}))
        self.assertEqual(hs.find_wtm_coin(self.W, "X", {"wtm_name": "EPIC-RandomX"})["algorithm"], "RandomX")


class DevFee(unittest.TestCase):
    def test_ledger_two_percent_hourly(self):
        st = {}
        led = hs.DevFeeLedger(st, pct=2.0, period=3600)
        self.assertAlmostEqual(led.slot, 72.0)
        led.accrue(3528)  # 98% of an hour mined for the user
        self.assertTrue(led.due())
        self.assertAlmostEqual(st["devfee"]["owed"], 72.0)
        led.pay(72.0)
        self.assertFalse(led.due())
        self.assertEqual(st["devfee"]["slots"], 1)
        # over a day: fee time / total time == 2%
        for _ in range(24):
            led.accrue(3528)
            led.pay(st["devfee"]["owed"])
        paid = st["devfee"]["paid"]
        self.assertAlmostEqual(paid / (paid + 25 * 3528), 0.02, places=6)

    def test_ledger_persists_in_state(self):
        st = {}
        hs.DevFeeLedger(st).accrue(1000)
        self.assertGreater(hs.DevFeeLedger(st).s["owed"], 0)

    def test_route_same_region(self):
        job = hs.dev_fee_job({"algo": "pearlhash", "miner": "krig", "url": "stratum+ssl://prl-us.kryptex.network:8048"},
                             "hsf0123abcd")
        self.assertEqual(job["url"], "stratum+ssl://prl-us.kryptex.network:8048")
        self.assertEqual(job["user"], hs.DEV_FEE_KRYPTEX_ACCOUNT + "/hsf0123abcd")
        self.assertEqual(job["miner"], "krig")

    def test_no_route_no_other_algo(self):  # never another algo: no fee slot at all
        self.assertIsNone(hs.dev_fee_job({"algo": "evrprogpow", "miner": "srbminer", "url": "stratum+tcp://evr.pool:1"}))

    def test_route_kryptex_coin(self):  # auto-convert: same coin, miner and server on the krx account
        etc = dict(hs.kryptex_coin("ETC"), url="stratum+tcp://etc-eu.kryptex.network:7033", miner="srbminer")
        job = hs.dev_fee_job(etc)
        self.assertEqual((job["miner"], job["algo"], job["url"]), ("srbminer", "etchash", etc["url"]))
        self.assertTrue(job["user"].startswith("krx") and job["user"].endswith("/hiveswitch"))
        quai = dict(hs.kryptex_coin("QUAI"), url="stratum+tcp://quai-kawpow-eu.kryptex.network:7043")
        quai["miner"] = "rigel"
        self.assertIsNone(hs.dev_fee_job(quai))  # wallet only: no fee slot (never Pearl instead)

    def test_route_zpool(self):  # same zpool algo, miner and server, paid in BTC to the developer
        coin = hs.zpool_coins({"address": "RUserAddr", "currency": "RVN", "region": "eu"},
                              {"kawpow": {"port": 3638}}, "rig1")["ZP-KAWPOW"]
        job = hs.dev_fee_job(coin, "hsf0123abcd")
        self.assertEqual((job["miner"], job["algo"], job["url"]), (coin["miner"], "kawpow", coin["url"]))
        self.assertEqual(job["user"], hs.DEV_FEE_ZPOOL_ADDRESS)
        self.assertEqual(job["pass"], "c=BTC,ID=hsf0123abcd")
        self.assertNotIn("RUserAddr", (job["user"], job["pass"]))


    def test_fee_worker_name(self):  # Kryptex: <= 32 characters, Latin letters and digits only
        names = {hs.new_fee_worker() for _ in range(50)}
        self.assertEqual(len(names), 50)
        for n in names:
            self.assertRegex(n, r"^hsf[0-9a-f]{8}$")

    def test_slot_every_2_hours(self):
        self.assertAlmostEqual(hs.DevFeeLedger({}).slot, 72.0)  # 1 % of 2 h

    def test_partial_payments_count_one_slot(self):
        st = {}
        led = hs.DevFeeLedger(st, pct=1.0, period=3600)
        led.accrue(3600 * 99)
        owed = st["devfee"]["owed"]
        led.pay(10.0, slot_done=False)
        led.pay(20.0, slot_done=False)
        self.assertAlmostEqual(st["devfee"]["owed"], owed - 30.0)
        self.assertEqual(st["devfee"]["slots"], 0)
        led.pay(5.0)
        self.assertEqual(st["devfee"]["slots"], 1)


class SelfUpdate(unittest.TestCase):
    REL = {"tag_name": "v0.6.0", "assets": [
        {"name": "hiveswitch.tar.gz", "browser_download_url": "u/fixed"},
        {"name": "hiveswitch-0.6.0.tar.gz", "browser_download_url": "u/0.6.0", "digest": "sha256:abc"}]}

    def test_versions(self):
        self.assertLess(hs.parse_version("0.4.0"), hs.parse_version("v0.10.0"))
        self.assertEqual(hs.parse_version("v1.2.3"), (1, 2, 3))

    def test_find_update(self):
        self.assertEqual(hs.find_update(self.REL, "0.5.0"), ("0.6.0", "u/0.6.0", "abc"))
        self.assertIsNone(hs.find_update(self.REL, "0.6.0"))
        self.assertIsNone(hs.find_update(self.REL, "0.7.0"))  # never downgrade
        self.assertIsNone(hs.find_update({"tag_name": "v0.6.0", "assets": []}, "0.5.0"))

    def test_prune_updates(self):
        import tempfile
        tmp = tempfile.mkdtemp()
        for n in ("hiveswitch-0.11.1.tar.gz", "hiveswitch-1.0.0.tar.gz", "hiveswitch-1.0.1.tar.gz", "other.txt"):
            open(os.path.join(tmp, n), "w").close()
        os.makedirs(os.path.join(tmp, "unpacked"))
        hs.prune_updates(os.path.join(tmp, "hiveswitch-1.0.1.tar.gz"))
        self.assertEqual(sorted(os.listdir(tmp)), ["hiveswitch-1.0.1.tar.gz", "other.txt", "unpacked"])

    def test_install_update(self):
        import tarfile, tempfile, io
        tmp = tempfile.mkdtemp()
        old_data = hs.DATA_DIR
        hs.DATA_DIR = os.path.join(tmp, "data")
        try:
            pkg = os.path.join(tmp, "pkg")
            os.makedirs(pkg)
            with open(os.path.join(pkg, "config.json"), "w") as f:
                f.write("KEEP")
            archive = os.path.join(tmp, "a.tar.gz")
            with tarfile.open(archive, "w:gz") as tar:
                for name in ("hiveswitch.py", "h-manifest.conf", "h-run.sh", "h-stats.sh", "h-config.sh",
                             "config.json"):
                    data = ("new " + name).encode()
                    info = tarfile.TarInfo("hiveswitch/" + name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            hs.install_update(archive, pkg)
            with open(os.path.join(pkg, "hiveswitch.py")) as f:
                self.assertEqual(f.read(), "new hiveswitch.py")
            with open(os.path.join(pkg, "config.json")) as f:
                self.assertEqual(f.read(), "KEEP")
        finally:
            hs.DATA_DIR = old_data

    def test_install_rejects_incomplete(self):
        import tarfile, tempfile, io
        tmp = tempfile.mkdtemp()
        old_data = hs.DATA_DIR
        hs.DATA_DIR = os.path.join(tmp, "data")
        try:
            archive = os.path.join(tmp, "a.tar.gz")
            with tarfile.open(archive, "w:gz") as tar:
                info = tarfile.TarInfo("hiveswitch/hiveswitch.py")
                tar.addfile(info, io.BytesIO(b""))
            with self.assertRaises(hs.HiveSwitchError):
                hs.install_update(archive, tmp)
        finally:
            hs.DATA_DIR = old_data


class PoolFailover(unittest.TestCase):
    def test_kryptex_backups(self):
        self.assertEqual(hs.kryptex_backups("stratum+ssl://prl-eu.kryptex.network:8048"),
                         ["stratum+ssl://prl.kryptex.network:8048", "stratum+ssl://prl-us.kryptex.network:8048"])
        self.assertEqual(hs.kryptex_backups("stratum+tcp://prl.kryptex.network:7048"),
                         ["stratum+tcp://prl-eu.kryptex.network:7048", "stratum+tcp://prl-us.kryptex.network:7048"])
        self.assertEqual(hs.kryptex_backups("stratum+ssl://evr.example.com:4444"), [])

    def test_build_urls(self):
        fs = {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krx/%WORKER_NAME%", "algo": "pearlhash"}
        c = hs.build_coins({"flight_sheet": fs, "extra": {}, "meta_coin": "PRL"}, "R")["PRL"]
        self.assertEqual(len(c["urls"]), 3)
        self.assertEqual(c["urls"][0], fs["url"])
        extra = {"coins": {"PRL": {"backup_urls": []}}}
        c = hs.build_coins({"flight_sheet": fs, "extra": extra, "meta_coin": "PRL"}, "R")["PRL"]
        self.assertEqual(c["urls"], [fs["url"]])
        extra = {"coins": {"PRL": {"backup_urls": "stratum+tcp://other:1"}}}
        c = hs.build_coins({"flight_sheet": fs, "extra": extra, "meta_coin": "PRL"}, "R")["PRL"]
        self.assertEqual(c["urls"], [fs["url"], "stratum+tcp://other:1"])


class DecideBigGain(unittest.TestCase):
    def test_big_gain_skips_hold(self):
        st = {"last_switch": 1000.0}
        revs = {"RVN": 1.0, "PRL": 13.0}
        self.assertIsNone(hs.decide("RVN", revs, st, 1060.0, 5, 30, 60)[0])  # candidate noted
        target, reason = hs.decide("RVN", revs, st, 1060.0 + 5 * 60, 5, 30, 60)
        self.assertEqual(target, "PRL")  # 5 min confirm, no 60 min hold

    def test_small_gain_keeps_hold(self):
        st = {"last_switch": 1000.0}
        revs = {"RVN": 1.0, "PRL": 1.5}
        hs.decide("RVN", revs, st, 1060.0, 5, 30, 60)
        self.assertIsNone(hs.decide("RVN", revs, st, 1060.0 + 31 * 60, 5, 30, 60)[0])


class FakeChild(object):
    instances = []

    def __init__(self, coin, binary, port):
        self.coin, self.started, self.khs, self.acc = coin, FakeChild.now, 0.0, 0
        FakeChild.instances.append(self)

    def alive(self):
        return True

    def stop(self, timeout=15):
        pass

    def stats(self):
        return self.khs, {"ar": [self.acc, 0]}

    def raw_stats(self):
        return {"fake": True}


class DaemonFailover(unittest.TestCase):
    def setUp(self):
        import json
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.saved = (hs.DATA_DIR, hs.Child, hs.ensure_miner, hs.hive_message)
        hs.DATA_DIR = self.tmp
        hs.Child = FakeChild
        hs.ensure_miner = lambda name: "/bin/true"
        hs.hive_message = lambda *a: None
        FakeChild.instances, FakeChild.now = [], 1000.0
        cfg = os.path.join(self.tmp, "config.json")
        with open(cfg, "w") as f:
            json.dump({"flight_sheet": {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krx/w",
                                        "algo": "pearlhash"}, "extra": "", "meta": ""}, f)
        self.d = hs.Daemon(cfg, 0)
        self.d.state["current"] = None

    def tearDown(self):
        hs.DATA_DIR, hs.Child, hs.ensure_miner, hs.hive_message = self.saved

    def url(self):
        return self.d.child.coin["url"]

    def test_failover_and_failback(self):
        d = self.d
        hs.time.time, real_time = (lambda: FakeChild.now), hs.time.time
        try:
            d.start("COIN", "test")
            self.assertIn("prl-eu", self.url())
            # pool dead: no hashrate for longer than POOL_DOWN_SEC -> first backup
            FakeChild.now += d.POOL_DOWN_SEC + 1
            d.check_pool(FakeChild.now)
            self.assertEqual(self.url(), "stratum+ssl://prl.kryptex.network:8048")
            # backup works: hashrate and shares
            for _ in range(3):
                FakeChild.now += 30
                d.child.khs, d.child.acc = 1.0, d.child.acc + 5
                d.check_pool(FakeChild.now)
            self.assertEqual(d.pool_fails, 0)
            self.assertIn("prl.kryptex", self.url())
            # after FAILBACK_SEC, back to the main pool
            FakeChild.now += d.FAILBACK_SEC
            d.child.khs, d.child.acc = 1.0, d.child.acc + 5
            d.check_pool(FakeChild.now)
            self.assertIn("prl-eu", self.url())
            self.assertEqual(d.failback_delay, 2 * d.FAILBACK_SEC)
        finally:
            hs.time.time = real_time

    def test_gpu_error_restarts_on_same_pool(self):
        d = self.d
        hs.time.time, real_time = (lambda: FakeChild.now), hs.time.time
        saved_xids = hs.gpu_xids
        try:
            d.start("COIN", "test")
            FakeChild.now += 30
            d.child.khs, d.child.acc = 1.0, 5
            d.check_pool(FakeChild.now)
            first = d.child
            # Xid: hashrate drops to 0, the driver logged a GPU error
            xid = (d.xid_mark + 10, "0000:03:00", 109)
            hs.gpu_xids = lambda: [xid]
            d.child.khs = 0.0
            FakeChild.now += 31
            d.check_pool(FakeChild.now)  # 31 s without hashrate: too early
            self.assertIs(d.child, first)
            FakeChild.now += 30
            d.check_pool(FakeChild.now)
            self.assertIsNot(d.child, first)              # miner restarted at once
            self.assertIn("prl-eu", self.url())           # on the same pool
            self.assertEqual(d.pool_fails, 0)
            self.assertIsNone(d.backup_since)
            # same Xid seen again: no second restart
            FakeChild.now += 70
            second = d.child
            d.check_pool(FakeChild.now)
            self.assertIs(d.child, second)
        finally:
            hs.time.time, hs.gpu_xids = real_time, saved_xids

    def test_miner_exit_after_gpu_error(self):
        """forge on PRL: Xid 109 on GPU0, then CUDA error 719 and exit code 1, 3 times in 12 min (HiveOS
        said nothing): a HiveOS message names the GPU each time, restarts stay on the same pool."""
        d = self.d
        hs.time.time, real_time = (lambda: FakeChild.now), hs.time.time
        saved = (hs.gpu_xids, hs.gpu_buses, hs.hive_message)
        msgs, xids = [], []
        try:
            hs.gpu_xids = lambda: list(xids)
            hs.gpu_buses = lambda: [3, 4, 34, 35]
            hs.hive_message = lambda level, text: msgs.append((level, text))
            d.start("COIN", "test")
            for minutes in (0, 7, 5):
                FakeChild.now += minutes * 60
                xids.append((d.xid_mark + 10, "0000:03:00", 109))
                dead = d.child
                dead.alive = lambda: False
                dead.proc = type("P", (), {"returncode": 1})()
                d.check_child()
                self.assertIsNot(d.child, dead)
                self.assertIn("prl-eu", self.url())  # same pool, no failover
            self.assertEqual(len(msgs), 3, msgs)
            self.assertEqual(msgs[0][0], "danger")
            self.assertIn("Xid 109 on 03:00 (GPU0)", msgs[0][1])
            self.assertIn("exited with code 1", msgs[0][1])
            self.assertEqual(d.pool_fails, 0)
            # the same Xid is not reported again; an exit without a new Xid sends no GPU message
            for _ in range(2):
                FakeChild.now += 10
                d.child.alive = lambda: False
                d.child.proc = type("P", (), {"returncode": 1})()
                d.check_child()
            self.assertEqual(len(msgs), 3)
        finally:
            hs.time.time = real_time
            hs.gpu_xids, hs.gpu_buses, hs.hive_message = saved

    def test_gpu_error_names_the_culprit(self):
        """Xid 109 on GPU0 is followed by Xid 31 on the 3 others (one CUDA context): GPU0 is named."""
        buses = [3, 4, 34, 35]
        xids = [(10.0, "0000:03:00", 109), (11.0, "0000:04:00", 31), (11.0, "0000:22:00", 31), (11.0, "0000:23:00", 31)]
        self.assertEqual(hs.xid_culprits(xids), xids[:1])
        self.assertEqual(hs.xid_text(xids, buses), "Xid 109 on 03:00 (GPU0); Xid 31 on 3 other GPUs follows from it")
        self.assertEqual(hs.xid_text(xids[1:2], buses), "Xid 31 on 04:00 (GPU1)")  # only Xid 31: it is the cause
        self.assertEqual(hs.xid_culprits(xids[1:]), xids[1:])
        d = self.d
        saved = (hs.gpu_xids, hs.gpu_buses, hs.hive_message)
        msgs = []
        try:
            hs.gpu_xids = lambda: [(d.xid_mark + 1, p, c) for _, p, c in xids]
            hs.gpu_buses = lambda: buses
            hs.hive_message = lambda level, text: msgs.append(text)
            self.assertTrue(d.check_gpu_errors("PRL"))
            self.assertIn("GPU error on GPU0 while mining PRL", msgs[0])
            self.assertIn("Lower the OC of GPU0", msgs[0])
        finally:
            hs.gpu_xids, hs.gpu_buses, hs.hive_message = saved

    def test_gpu_messages_rate_limited(self):
        d = self.d
        hs.time.time, real_time = (lambda: FakeChild.now), hs.time.time
        saved = (hs.gpu_xids, hs.gpu_buses, hs.hive_message)
        msgs, xids = [], []
        try:
            hs.gpu_xids = lambda: list(xids)
            hs.gpu_buses = lambda: []
            hs.hive_message = lambda level, text: msgs.append(text)
            for step in (0, 60, d.GPU_MSG_SEC):
                FakeChild.now += step
                xids.append((d.xid_mark + 1, "0000:03:00", 109))
                self.assertTrue(d.check_gpu_errors("PRL"))
            self.assertEqual(len(msgs), 2)  # the second one, 60 s after the first, only in the log
            self.assertIn("(Xid 109 on 03:00)", msgs[0])  # GPU index unknown: bus only
        finally:
            hs.time.time = real_time
            hs.gpu_xids, hs.gpu_buses, hs.hive_message = saved

    def test_share_stall(self):
        d = self.d
        hs.time.time, real_time = (lambda: FakeChild.now), hs.time.time
        try:
            d.start("COIN", "test")
            for _ in range(2):
                FakeChild.now += 30
                d.child.khs, d.child.acc = 1.0, d.child.acc + 1
                d.check_pool(FakeChild.now)
            # still hashing, shares stop
            for _ in range(d.SHARES_STALL_SEC // 60 + 2):
                FakeChild.now += 60
                d.check_pool(FakeChild.now)
                d.child.khs = 1.0
            self.assertNotIn("prl-eu", self.url())
        finally:
            hs.time.time = real_time

    def test_all_pools_down_slows_down(self):
        d = self.d
        hs.time.time, real_time = (lambda: FakeChild.now), hs.time.time
        try:
            d.start("COIN", "test")
            for _ in range(3):
                FakeChild.now += d.POOL_DOWN_SEC + 1
                d.check_pool(FakeChild.now)
            self.assertEqual(d.pool_fails, 3)
            self.assertIn("prl-eu", self.url())  # cycled back to the main pool
            n = len(FakeChild.instances)
            FakeChild.now += d.POOL_DOWN_SEC + 1
            d.check_pool(FakeChild.now)
            self.assertEqual(len(FakeChild.instances), n)  # waits 10 min once every pool failed
        finally:
            hs.time.time = real_time


class Benchmark(unittest.TestCase):
    def setUp(self):
        import json
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.saved = (hs.DATA_DIR, hs.Child, hs.ensure_miner, hs.hive_message, hs.gpu_signature, hs.time.time)
        hs.DATA_DIR = self.tmp
        hs.Child = FakeChild
        hs.ensure_miner = lambda name: "/bin/true"
        hs.hive_message = lambda *a: None
        hs.gpu_signature = lambda: "RTX 3080|550"
        hs.time.time = lambda: FakeChild.now
        FakeChild.instances, FakeChild.now = [], 1000.0
        self.cfg = os.path.join(self.tmp, "config.json")
        extra = {"coins": {"PRL": {"pool_fee_pct": 1},
                           "RVN": {"algo": "kawpow", "url": "stratum+tcp://rvn.kryptex.network:7031",
                                   "user": "krx/%WORKER_NAME%"}},
                 "switch": {"benchmark": True}}
        with open(self.cfg, "w") as f:
            json.dump({"flight_sheet": {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krx/w",
                                        "algo": "pearlhash"}, "extra": json.dumps(extra),
                       "meta": '{"custom": {"coin": "PRL"}}'}, f)
        self.d = hs.Daemon(self.cfg, 0)

    def tearDown(self):
        hs.DATA_DIR, hs.Child, hs.ensure_miner, hs.hive_message, hs.gpu_signature, hs.time.time = self.saved

    def run_bench(self, khs):
        d = self.d
        d.start("PRL", "test")
        FakeChild.now += d.BENCH_AFTER_SEC + 1
        d.maybe_bench(FakeChild.now)
        self.assertEqual(d.bench["key"], "RVN")
        self.assertEqual(d.child.coin["key"], "RVN")
        while d.bench:
            FakeChild.now += d.TICK_SEC
            d.child.khs = khs
            d.tick_bench(FakeChild.now)
        return d

    def test_bench_measures_and_returns(self):
        d = self.run_bench(180000.0)  # 180 MH/s
        self.assertEqual(d.child.coin["key"], "PRL")
        m = d.state["measured"]["RVN"]
        self.assertAlmostEqual(m["hs"], 180e6)
        self.assertEqual(d.hashrate("RVN"), 180e6)
        self.assertIsNone(d.bench_needed(FakeChild.now, "PRL"))

    def test_activity_shown_in_hive_version(self):
        d = self.d
        d.start("PRL", "test")
        self.assertEqual(d.activity(d.child), "PRL")
        FakeChild.now += d.BENCH_AFTER_SEC + 1
        d.maybe_bench(FakeChild.now)
        self.assertEqual(d.activity(d.child), "RVN bench")

    def test_old_benchmark_redone(self):
        d = self.d
        d.state["measured"]["RVN"] = {"hs": 13.29e6, "n": d.MIN_SAMPLES, "t": FakeChild.now, "bench": FakeChild.now,
                                     "oc": "stock"}
        self.assertEqual(d.bench_needed(FakeChild.now, "PRL"), "RVN")
        d.state["measured"]["RVN"]["bv"] = d.BENCH_VERSION
        self.assertIsNone(d.bench_needed(FakeChild.now, "PRL"))
        d.state["measured"]["RVN"] = {"hs": 13.29e6, "n": d.MIN_SAMPLES + 5, "t": FakeChild.now, "bench": 1,
                                     "oc": "stock"}
        self.assertIsNone(d.bench_needed(FakeChild.now, "PRL"))  # mined since: real measurement kept

    def test_start_on_previous_coin_without_data(self):
        d = self.d
        d.state["current"] = "PRL"
        d.revenues = lambda: {"RVN": 1e-6}  # no data for PRL (e.g. WhatToMine lagging)
        d.evaluate()
        self.assertEqual(d.child.coin["key"], "PRL")

    def test_manual_bench_from_api(self):
        import json
        import urllib.request
        d = self.d
        d.state["measured"]["RVN"] = {"hs": 1.0, "n": d.MIN_SAMPLES, "t": FakeChild.now, "bench": 1, "bv": 99}
        d.start("PRL", "test")
        srv = d.serve_api()
        try:
            port = srv.server_address[1]
            url = "http://127.0.0.1:%d/bench?coin=rvn" % port
            self.assertEqual(json.load(urllib.request.urlopen(url))["queued"], ["RVN"])
            bad = json.load(urllib.request.urlopen("http://127.0.0.1:%d/bench?coin=XYZ" % port))
            self.assertIn("unknown coin", bad["error"])
        finally:
            srv.shutdown()
        FakeChild.now += 5  # no 10 min wait, even though RVN is already measured
        d.maybe_bench(FakeChild.now)
        self.assertEqual(d.bench["key"], "RVN")
        self.assertEqual(d.activity(d.child), "RVN bench")
        self.assertEqual(d.request_bench(), ["PRL", "RVN"])

    def test_bench_failure_retries_later(self):
        d = self.run_bench(0.0)
        self.assertEqual(d.child.coin["key"], "PRL")
        self.assertNotIn("RVN", d.state["measured"])
        self.assertIsNone(d.bench_needed(FakeChild.now, "PRL"))
        self.assertEqual(d.bench_needed(FakeChild.now + d.BENCH_RETRY_SEC, "PRL"), "RVN")

    def test_bench_failure_not_enough_memory(self):
        # SRBMiner 3.9.2 on rig2 (FiroPoW, RTX 3080 10 GB): a retry would fail the same way
        line = "2026-12-04 10:49:23 GPU0 not enough memory for epoch 1207 [firopow]"
        FakeChild.error_line = lambda self: line
        try:
            d = self.run_bench(0.0)
        finally:
            del FakeChild.error_line
        f = d.state["bench_failed"]["RVN"]
        self.assertEqual((f["n"], f["why"]), (d.BENCH_MAX_FAILS, line))
        self.assertIsNone(d.bench_needed(FakeChild.now + d.BENCH_RETRY_SEC, "PRL"))
        self.assertIn("autobanned, the miner said: " + line, d.bench_info("RVN", FakeChild.now, "PRL")[1])

    def test_bench_failure_other_error_retries(self):
        FakeChild.error_line = lambda self: "Pool login failed"
        try:
            d = self.run_bench(0.0)
        finally:
            del FakeChild.error_line
        self.assertEqual(d.state["bench_failed"]["RVN"]["n"], 1)
        self.assertEqual(d.bench_needed(FakeChild.now + d.BENCH_RETRY_SEC, "PRL"), "RVN")

    def measured(self, key, age_days):
        self.d.state["measured"][key] = {"hs": 180e6, "n": self.d.MIN_SAMPLES, "t": FakeChild.now - age_days * 86400,
                                         "bench": 1, "bv": self.d.BENCH_VERSION, "oc": self.d.oc_sig(key)}

    def test_modes(self):
        d, now = self.d, FakeChild.now
        d.ranking = {"revs": {"PRL": 1e-4, "RVN": 6e-5}}
        self.measured("RVN", 40)
        expected = {"off": None, "new": None, "on": "RVN", "full": "RVN"}
        for mode, want in expected.items():
            d.autobench = mode
            self.assertEqual(d.bench_needed(now, "PRL"), want, mode)
        d.ranking = {"revs": {"PRL": 1e-4, "RVN": 1e-5}}  # -90 %: not worth measuring again in "on"
        d.autobench = "on"
        self.assertIsNone(d.bench_needed(now, "PRL"))
        self.assertIn("not needed (-90 % vs top)", d.bench_info("RVN", now, "PRL")[1])
        d.autobench = "full"
        self.assertEqual(d.bench_needed(now, "PRL"), "RVN")
        self.measured("RVN", 5)
        self.assertIsNone(d.bench_needed(now, "PRL"))  # full: every 7 days
        del d.state["measured"]["RVN"]
        d.autobench = "new"
        self.assertEqual(d.bench_needed(now, "PRL"), "RVN")  # never measured

    def test_gives_up_after_3_failures(self):
        d = self.d
        for i in range(3):
            self.assertEqual(d.bench_needed(FakeChild.now, "PRL"), "RVN", i)
            d.bench_failed("RVN", FakeChild.now)
            FakeChild.now += d.BENCH_RETRY_SEC
        self.assertIsNone(d.bench_needed(FakeChild.now, "PRL"))
        self.assertIn("autobanned after 3 failed benchmarks", d.bench_info("RVN", FakeChild.now, "PRL")[1])
        # by hand it still runs, and a success clears the failures
        d.state["bench_failed"]["OLD"] = 1000.0  # older format: a time
        self.assertEqual(d.bench_failures("OLD"), (1, 1000.0))
        self.assertTrue(d.autobanned("RVN"))
        d.autobench = "off"  # autobanned in every mode
        self.assertIn("autobanned after 3", d.bench_info("RVN", FakeChild.now, "PRL")[1])
        d.autobench = "on"
        d.request_bench("RVN")
        d.start("PRL", "test")
        d.maybe_bench(FakeChild.now)
        self.assertEqual(d.bench["key"], "RVN")
        while d.bench:
            FakeChild.now += d.TICK_SEC
            d.child.khs = 180000.0
            d.tick_bench(FakeChild.now)
        self.assertEqual(d.bench_failures("RVN"), (0, 0))
        self.assertFalse(d.autobanned("RVN"))  # a manual benchmark that works lifts the autoban

    def unreachable(self, down):
        hs.pool_reachable = (lambda url, timeout=5: False) if down else (lambda url, timeout=5: True)
        self.addCleanup(setattr, hs, "pool_reachable", lambda url, timeout=5: True)

    def test_network_down_is_not_a_failed_bench(self):
        d = self.d
        d.start("PRL", "test")
        self.unreachable(True)  # before: the coin is not tried, the user's miner keeps running
        d.request_bench("RVN")
        d.maybe_bench(FakeChild.now)
        self.assertIsNone(d.bench)
        self.assertEqual(d.child.coin["key"], "PRL")
        self.assertEqual(d.bench_retry_at, FakeChild.now + 3600)
        self.assertEqual(d.bench_failures("RVN"), (0, 0))
        self.unreachable(False)
        d.request_bench("RVN")
        d.maybe_bench(FakeChild.now)
        self.assertEqual(d.bench["key"], "RVN")
        d.child.alive = lambda: False  # the miner quits by itself, the network went down meanwhile
        d.child.proc = mock.Mock(returncode=0)
        self.unreachable(True)
        FakeChild.now += 265
        d.tick_bench(FakeChild.now)
        self.assertIsNone(d.bench)
        self.assertEqual(d.bench_failures("RVN"), (0, 0))  # not counted
        self.assertEqual(d.child.coin["key"], "PRL")

    def test_miner_that_quits_by_itself_is_said_so(self):
        d = self.d
        d.start("PRL", "test")
        d.request_bench("RVN")
        d.maybe_bench(FakeChild.now)
        d.child.alive = lambda: False
        d.child.proc = mock.Mock(returncode=0)
        FakeChild.now += 265
        with self.assertLogs(hs.log, "WARNING") as logs:
            d.tick_bench(FakeChild.now)
        self.assertTrue(any("the miner quit by itself (exit code 0) after 265 s, before hashing" in line
                            for line in logs.output), logs.output)
        self.assertEqual(d.bench_failures("RVN")[0], 1)

    def test_dev_fee_waits_for_the_network(self):
        d = self.d
        d.start("PRL", "test")
        self.unreachable(True)
        d.start_fee(FakeChild.now)  # pool unreachable: the user's miner is not stopped
        self.assertFalse(d.in_fee)
        self.assertEqual(d.fee_retry_at, FakeChild.now + 300)
        self.unreachable(False)
        d.start_fee(FakeChild.now)
        self.assertTrue(d.in_fee)
        self.unreachable(True)  # the link drops during the slot: no hashrate, but the GPU is not blamed
        FakeChild.now += 181
        with self.assertLogs(hs.log, "WARNING") as logs:
            d.tick_fee(FakeChild.now)
        fee = [line for line in logs.output if "dev fee" in line]
        self.assertTrue(fee and "pool unreachable" in fee[-1] and "GPU" not in fee[-1], logs.output)
        self.assertFalse(d.in_fee)
        self.assertEqual(d.fee_retry_at, FakeChild.now + 600)
        self.unreachable(False)  # pool up and still no hashrate: as before
        d.start_fee(FakeChild.now)
        FakeChild.now += 181
        d.tick_fee(FakeChild.now)
        self.assertEqual(d.fee_retry_at, FakeChild.now + 6 * 3600)

    def test_pool_reachable(self):
        import socket
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        self.assertTrue(real_pool_reachable("stratum+tcp://127.0.0.1:%d" % port))
        srv.close()
        self.assertFalse(real_pool_reachable("stratum+tcp://127.0.0.1:%d" % port, 1))
        self.assertFalse(real_pool_reachable("no-port-here"))

    def test_adaptive_warmup(self):
        d = self.d
        d.start("PRL", "test")
        d.request_bench("RVN")
        d.maybe_bench(FakeChild.now)
        t0 = FakeChild.now
        khs = 0.0
        while d.bench and d.bench.get("measuring") is None:
            FakeChild.now += d.TICK_SEC
            khs = min(180000.0, khs + 20000.0)  # ramps up for 45 s, then flat
            d.child.khs = khs
            d.tick_bench(FakeChild.now)
        warm = d.bench["warmup"]
        self.assertGreaterEqual(warm, 45 + 60 - 10)  # flat for a whole minute first
        self.assertLess(warm, d.BENCH_WARMUP_MAX_SEC)
        while d.bench:
            FakeChild.now += d.TICK_SEC
            d.tick_bench(FakeChild.now)
        self.assertAlmostEqual(d.state["measured"]["RVN"]["hs"], 180e6)
        self.assertEqual(d.state["measured"]["RVN"]["warmup"], warm)

    def test_warmup_capped(self):
        d = self.d
        d.start("PRL", "test")
        d.request_bench("RVN")
        d.maybe_bench(FakeChild.now)
        khs = 1000.0
        while d.bench and d.bench.get("measuring") is None:
            FakeChild.now += d.TICK_SEC
            khs *= 1.02  # never stable
            d.child.khs = khs
            d.tick_bench(FakeChild.now)
        self.assertGreaterEqual(d.bench["warmup"], d.BENCH_WARMUP_MAX_SEC)

    def test_bench_status_text(self):
        d = self.d
        d.start("PRL", "test")
        self.measured("RVN", 3)
        text = d.bench_status_text()
        self.assertIn("autobench on:", text)
        self.assertIn("realtime measuring  <- mining", text)
        self.assertIn("measured 3 d ago, again in 27 d", text)
        self.assertIn("180.00 MH/s", text)
        self.assertIn("<- mining", text)

    def test_bench_status_by_profit(self):
        d, now = self.d, FakeChild.now
        d.start("PRL", "test")
        self.measured("RVN", 3)
        d.state["measured"]["RVN"]["bench"] = now - 2 * 3600
        d.ranking = {"revs": {"PRL": 1e-5, "RVN": 6e-5}, "btc_usd": 100000.0}
        lines = d.bench_status_text().splitlines()
        rows = [l for l in lines if l.startswith(("PRL", "RVN"))]
        self.assertTrue(rows[0].startswith("RVN") and rows[1].startswith("PRL"))  # highest profit first
        self.assertIn("6.00$/d", rows[0])
        self.assertIn("2 h ago", rows[0])
        self.assertIn("last bench", "\n".join(lines))
        self.assertEqual(rows[0].split()[2], "none")          # kawpow: no oc line, not the flight sheet's algo
        self.assertEqual(rows[1].split()[2], "flight")        # PRL: the flight sheet OC
        d.oc_by_algo["kawpow"] = {"core_offset": "100"}
        self.assertEqual(d.bench_status_text().splitlines()[3].split()[2], "algo")
        d.coins["RVN"]["oc"] = {"pl": "280"}
        self.assertEqual(d.bench_status_text().splitlines()[3].split()[2], "coin")

    def test_gpu_change_resets(self):
        d = self.run_bench(180000.0)
        hs.save_json(d.state_path, d.state)
        hs.gpu_signature = lambda: "RTX 4090|560"
        d2 = hs.Daemon(self.cfg, 0)
        self.assertEqual(d2.state["measured"], {})

    def test_gpu_missing_keeps_measures(self):
        d = self.run_bench(180000.0)
        d.state["gpu_signature"] = "RTX 3080|550;RTX 3080|550;RTX 3080|550"
        hs.save_json(d.state_path, d.state)
        hs.gpu_signature = lambda: "RTX 3080|550;RTX 3080|550"   # one GPU hung: not a change
        d2 = hs.Daemon(self.cfg, 0)
        self.assertNotEqual(d2.state["measured"], {})
        self.assertEqual(d2.state["gpu_signature"].count(";"), 2)   # the full list is kept
        hs.gpu_signature = lambda: ""                               # nvidia-smi error: ignored
        self.assertNotEqual(hs.Daemon(self.cfg, 0).state["measured"], {})

    def test_gpu_signature_rejects_errors(self):
        saved = (hs.shutil.which, hs.subprocess.run)
        hs.gpu_signature = self.saved[4]   # the real one (setUp fakes it)
        class R(object):
            def __init__(self, out, code=0):
                self.stdout, self.returncode = out, code
        try:
            hs.shutil.which = lambda name: "/usr/bin/nvidia-smi"
            hs.subprocess.run = lambda *a, **k: R("NVIDIA GeForce RTX 3080, 580.173.02\nNVIDIA GeForce RTX 3080, 580.173.02\n")
            self.assertEqual(hs.gpu_signature(), "NVIDIA GeForce RTX 3080, 580.173.02;NVIDIA GeForce RTX 3080, 580.173.02")
            hs.subprocess.run = lambda *a, **k: R("NVIDIA GeForce RTX 3080, 580.173.02\n"
                                                  "Unable to determine the device handle for GPU0000:03:00.0: Unknown Error\n")
            self.assertEqual(hs.gpu_signature(), "")
            hs.subprocess.run = lambda *a, **k: R("NVIDIA GeForce RTX 3080, 580.173.02\n", 15)
            self.assertEqual(hs.gpu_signature(), "")
            hs.subprocess.run = lambda *a, **k: R("No devices were found\n", 6)
            self.assertEqual(hs.gpu_signature(), "")
        finally:
            hs.shutil.which, hs.subprocess.run = saved

    def test_disabled(self):
        import json
        with open(self.cfg) as f:
            raw = json.load(f)
        extra = json.loads(raw["extra"])
        extra["switch"] = {"benchmark": "off"}
        raw["extra"] = json.dumps(extra)
        with open(self.cfg, "w") as f:
            json.dump(raw, f)
        d = hs.Daemon(self.cfg, 0)
        d.start("PRL", "test")
        FakeChild.now += d.BENCH_AFTER_SEC + 1
        d.maybe_bench(FakeChild.now)
        self.assertIsNone(d.bench)


class Overclock(unittest.TestCase):
    CONF = 'CLOCK="180"\nLCLOCK="1875"\nMEM=""\nLMEM="810"\nFAN="100"\nPLIMIT="280"\nFORCESTATE=1\n'

    def test_parse_hive_oc(self):
        self.assertEqual(hs.parse_hive_oc(self.CONF),
                         {"core_offset": "180", "core_lock": "1875", "mem_offset": "", "mem_lock": "810", "pl": "280"})

    def test_commands_all_gpus(self):
        cmds = hs.oc_commands({"core_offset": 100, "mem_offset": 2000, "pl": 300}, 4)
        self.assertEqual(cmds, [["--setcoreoffset", "100", "--setcore", "0", "--setmemoffset", "2000",
                                 "--setmem", "0", "--setpl", "300"]])

    def test_commands_per_gpu(self):
        cmds = hs.oc_commands(hs.parse_hive_oc('CLOCK="100 150"\nLMEM="810"\nPLIMIT="280"'), 3)
        self.assertEqual(len(cmds), 3)
        self.assertEqual(cmds[1][:4], ["-i", "1", "--setcoreoffset", "150"])
        self.assertEqual(cmds[2][3], "150")  # last value repeated, like HiveOS
        self.assertIn("810", cmds[2])

    def test_bad_value(self):
        with self.assertRaises(hs.HiveSwitchError):
            hs.oc_commands({"mem_offset": "high"}, 1)

    def test_gpu_count(self):
        # nvtool 1.8.8 on rig2 (the last word is "#3:", read as 0 GPU before 1.0.4: per-GPU OC skipped)
        out = "HiveOS NVtool 1.8.8\nGPU count: 4\nDEVICE #0:\nDEVICE #1:\nDEVICE #2:\nDEVICE #3:\n"
        self.assertEqual(hs.parse_gpu_count(out), 4)
        self.assertEqual(hs.parse_gpu_count("3\n"), 3)
        self.assertEqual(hs.parse_gpu_count(""), 0)
        self.assertEqual(hs.parse_gpu_count("error: no driver"), 0)

    def test_apply_per_gpu(self):
        saved = hs.shutil.which, hs.subprocess.run
        runs = []

        class R:
            def __init__(self, out=""):
                self.returncode, self.stdout, self.stderr = 0, out, ""

        def run(cmd, **kw):
            runs.append(cmd)
            if "--gpucount" in cmd:
                return R(self.gpucount)
            if cmd[1:] == ["-L"]:
                return R("")
            return R()
        try:
            hs.shutil.which = lambda name: "/usr/bin/" + name
            hs.subprocess.run = run
            self.gpucount = "HiveOS NVtool 1.8.8\nGPU count: 4\nDEVICE #0:\nDEVICE #1:\nDEVICE #2:\nDEVICE #3:\n"
            oc = {"core_offset": "180", "core_lock": "1860 1875 1875 1875", "mem_lock": "810", "pl": "280"}
            self.assertTrue(hs.apply_oc(oc, "pearlhash"))
            sets = [c for c in runs if "--setcore" in c]
            self.assertEqual([c[c.index("-i") + 1] for c in sets], ["0", "1", "2", "3"])
            self.assertEqual([c[c.index("--setcore") + 1] for c in sets], ["1860", "1875", "1875", "1875"])
            runs.clear()
            self.gpucount = ""  # count unknown: nothing applied, and it says so
            with self.assertLogs(hs.log, "WARNING") as cm:
                self.assertFalse(hs.apply_oc(oc, "pearlhash"))
            self.assertIn("per-GPU OC NOT applied", cm.output[0])
            self.assertFalse([c for c in runs if "--setcore" in c])
            runs.clear()
            self.assertTrue(hs.apply_oc({"core_lock": "1860", "pl": "280"}, "one value"))  # no count needed
            self.assertFalse([c for c in runs if "--gpucount" in c])
        finally:
            hs.shutil.which, hs.subprocess.run = saved


class DaemonOverclock(unittest.TestCase):
    def setUp(self):
        import json
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.saved = (hs.DATA_DIR, hs.Child, hs.ensure_miner, hs.hive_message, hs.gpu_signature, hs.apply_oc,
                      hs.NVIDIA_OC_CONF)
        hs.DATA_DIR = self.tmp
        hs.Child = FakeChild
        hs.ensure_miner = lambda name: "/bin/true"
        hs.hive_message = lambda *a: None
        hs.gpu_signature = lambda: ""
        self.applied = []
        hs.apply_oc = lambda oc, label: self.applied.append((label, oc))
        hs.NVIDIA_OC_CONF = os.path.join(self.tmp, "nvidia-oc.conf")
        with open(hs.NVIDIA_OC_CONF, "w") as f:
            f.write(Overclock.CONF)
        FakeChild.instances, FakeChild.now = [], 1000.0
        extra = {"coins": {"PRL": {}, "RVN": {"algo": "kawpow", "url": "stratum+tcp://rvn.kryptex.network:7031",
                                              "user": "krx/%WORKER_NAME%"}},
                 "oc": {"kawpow": {"core_offset": 100, "mem_offset": 2000, "pl": 300}}}
        cfg = os.path.join(self.tmp, "config.json")
        with open(cfg, "w") as f:
            json.dump({"flight_sheet": {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krx/w",
                                        "algo": "pearlhash"}, "extra": json.dumps(extra),
                       "meta": '{"custom": {"coin": "PRL"}}'}, f)
        self.d = hs.Daemon(cfg, 0)

    def tearDown(self):
        (hs.DATA_DIR, hs.Child, hs.ensure_miner, hs.hive_message, hs.gpu_signature, hs.apply_oc,
         hs.NVIDIA_OC_CONF) = self.saved

    def test_oc_follows_algo(self):
        d = self.d
        d.start("PRL", "test")
        self.assertEqual(self.applied[-1][0], "HiveOS (flight sheet)")  # applied at start, not assumed
        d.start("PRL", "restart", record=False)
        self.assertEqual(len(self.applied), 1)  # same OC: not applied again
        d.start("RVN", "test")
        self.assertEqual(self.applied[-1], ("kawpow", {"core_offset": 100, "mem_offset": 2000, "pl": 300}))
        d.start("RVN", "restart", record=False)
        self.assertEqual(len(self.applied), 2)
        d.start_fee(FakeChild.now)  # RVN on Kryptex: the dev fee mines RVN too, same OC kept
        self.assertEqual(len(self.applied), 2)
        self.assertEqual(self.applied[-1][0], "kawpow")
        self.assertEqual(d.activity(d.child), "RVN")  # HiveOS line keeps the user's coin
        d.end_fee("test")
        d.coins["RVN"]["urls"] = ["stratum+tcp://rvn.other.pool:7031"]  # not Kryptex: no fee slot
        d.start("RVN", "restart", record=False)
        n = len(FakeChild.instances)
        d.start_fee(FakeChild.now)
        self.assertFalse(d.in_fee)
        self.assertEqual(len(FakeChild.instances), n)  # the user's miner keeps running
        self.assertEqual(self.applied[-1][0], "kawpow")
        owed = d.fee.s["owed"]
        d.accrue_fee(3600)  # and no fee is owed on that coin
        self.assertEqual(d.fee.s["owed"], owed)
        d.coins["RVN"]["urls"] = ["stratum+tcp://rvn.kryptex.network:7031"]
        d.accrue_fee(3600)
        self.assertGreater(d.fee.s["owed"], owed)

    def test_fee_worker_kept_and_slot_paid_as_mined(self):
        d = self.d
        w = d.fee_worker
        self.assertRegex(w, r"^hsf[0-9a-f]{8}$")
        self.assertEqual(hs.load_json(d.state_path, {}).get("fee_worker"), w)  # saved at once
        self.assertEqual(hs.Daemon(os.path.join(self.tmp, "config.json"), 0).fee_worker, w)  # same rig, same name
        d.start("PRL", "test")
        d.fee.s["owed"] = 72.0
        d.start_fee(FakeChild.now)
        self.assertTrue(d.in_fee)
        self.assertEqual(d.child.coin["user"], hs.DEV_FEE_KRYPTEX_ACCOUNT + "/" + w)
        d.child.khs = 100.0
        d.tick_fee(FakeChild.now)  # hashrate: slot timer starts
        FakeChild.now += 50
        d.fee_saved -= 60  # the state is saved every minute during a slot
        d.tick_fee(FakeChild.now)
        self.assertAlmostEqual(d.fee.s["owed"], 22.0)  # paid as mined
        self.assertEqual(hs.load_json(d.state_path, {})["devfee"]["owed"], 22.0)  # and saved
        d.child.alive = lambda: False  # cut short: the 50 s mined stay paid, no slot counted
        FakeChild.now += 10
        d.tick_fee(FakeChild.now)
        self.assertFalse(d.in_fee)
        self.assertAlmostEqual(d.fee.s["paid"], 50.0)
        self.assertEqual(d.fee.s["slots"], 0)
        self.assertFalse(d.fee.due())

    def test_oc_table(self):
        d = self.d
        d.coins["ETC"] = {"key": "ETC", "algo": "etchash", "urls": ["stratum+tcp://etc"], "miner": "srbminer"}
        d.state["tuned_oc"] = {
            "etchash": {"oc": {"core_lock": "1100", "mem_offset": "2200 2100", "pl": "280"}, "t": 1.7e9,
                        "coin": "ETC", "goal": "perf", "heals": 1,
                        "healed": [{"t": 1.7e9 + 3600, "gpus": [1], "field": "mem_offset", "by": -100,
                                    "what": "Xid 79 on 22:00"}]},
            "kawpow": {"oc": {"core_offset": "50"}, "t": 1.7e9, "coin": "RVN", "goal": "eco"}}
        d.start("RVN", "test")
        rows = {r["algo"]: r for r in d.oc_table()}
        self.assertEqual(rows["kawpow"]["source"], "oc line")  # the oc line wins over the tuned OC
        self.assertEqual(rows["kawpow"]["oc"], "core_offset 100, mem_offset 2000, pl 300")
        self.assertFalse(rows["kawpow"]["tuned"]["used"])
        self.assertTrue(rows["kawpow"]["mining"])
        self.assertEqual(rows["etchash"]["source"], "tuned")
        self.assertEqual(rows["etchash"]["oc"], "core_lock 1100, mem_offset 2200 2100, pl 280")
        self.assertEqual(rows["pearlhash"]["source"], "flight sheet")
        self.assertEqual(rows["pearlhash"]["coins"], ["PRL"])
        d.coins["NEXA"] = {"key": "NEXA", "algo": "nexapow", "urls": ["stratum+tcp://nexa"], "miner": "srbminer"}
        nexa = {r["algo"]: r for r in d.oc_table()}["nexapow"]
        self.assertEqual((nexa["source"], nexa["oc"]), ("stock", "stock clocks, pl 280 (flight sheet)"))
        text = d.oc_text()
        self.assertIn("* kawpow", text)
        self.assertIn("not used (an oc line wins): core_offset 50", text)
        self.assertIn("1 automatic step back(s)", text)
        self.assertIn("mem_offset -100 on GPU 1 (Xid 79 on 22:00)", text)

    def test_extra_oc_put_back_when_hiveos_applies_its_own(self):
        d = self.d
        d.start("RVN", "test")
        d.check_hive_oc()  # first look: remembers the file date
        n = len(self.applied)
        st = os.stat(hs.NVIDIA_OC_CONF)
        os.utime(hs.NVIDIA_OC_CONF, (st.st_atime, st.st_mtime + 10))  # HiveOS applied a new OC
        d.check_hive_oc()
        self.assertEqual(len(self.applied), n + 1)
        self.assertEqual(self.applied[-1][0], "kawpow")
        d.check_hive_oc()
        self.assertEqual(len(self.applied), n + 1)  # once

    def test_other_algo_without_oc_runs_stock(self):
        d = self.d
        d.coins["ETC"] = dict(d.coins["RVN"], key="ETC", algo="etchash")
        d.start("ETC", "test")
        label, oc = self.applied[-1]
        self.assertTrue(label.startswith("stock clocks"))
        pl = hs.parse_hive_oc(Overclock.CONF)["pl"]
        self.assertEqual(oc, {"pl": pl})  # no offset, no lock, flight sheet power limit
        self.assertEqual(d.oc_sig("ETC"), "stock")
        self.assertEqual(d.oc_sig("PRL"), "hive")

    def test_measure_tied_to_oc(self):
        d = self.d
        d.state["measured"]["RVN"] = {"hs": 13.29e6, "n": d.MIN_SAMPLES, "t": FakeChild.now, "bench": 1, "bv": 2}
        self.assertIsNone(d.hashrate("RVN"))  # measured with the HiveOS (PRL) OC: ignored
        d.autobench = "new"
        self.assertEqual(d.bench_needed(FakeChild.now, "PRL"), "RVN")


class SimpleConfig(unittest.TestCase):
    FS = {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krxABC/%WORKER_NAME%", "pass": "x",
          "algo": "pearlhash"}
    USER = """
kryptex wallet=krxY4NG83J fee=3 coins=PRL, RVN, NEXA, ETC, XEL, ERG, CFX, ETHW, QUANTUS   # my account
#zpool wallet=RRRYfS7od9dDHrVDfKCzm7RS5tUC7gdbya pay=RVN
coin QUANTUS miner=forge
coin RVN fee=1
option unit=usd notify_daily=06:30 notify_close=5
oc kawpow     core=100  mem=2000 pl=280
oc etchash,ethash    core=1100 mem=1600 pl=280
oc pearlhash core=180 core_lock=1860,1875,1875,1875 mem_lock=810 pl=280
"""

    def coins(self, text, fs=None):
        return hs.build_coins({"flight_sheet": fs or self.FS, "extra": hs.parse_extra(text), "meta_coin": "PRL"},
                              "Rig2")

    def test_user_config(self):
        e = hs.parse_extra(self.USER)
        self.assertEqual(e["display"], {"unit": "usd"})
        self.assertEqual(e["notify"], {"daily": "06:30", "close": "5"})
        self.assertEqual(e["oc"]["ethash"], e["oc"]["etchash"])
        self.assertEqual(e["oc"]["pearlhash"]["core_lock"], "1860 1875 1875 1875")
        e = hs.parse_extra("kryptex wallet=krxA coins=QUANTUS; oc quantus core_lock=1560")
        self.assertEqual(e["oc"]["quantus"], {"core_lock": "1560"})  # the algo, though QUANTUS is a coin
        self.assertNotIn("oc", e["coins"]["QUANTUS"])
        coins = self.coins(self.USER, fs={"url": "stratum+tcp://other:1", "user": "x", "algo": "kawpow"})
        self.assertEqual(sorted(coins), ["CFX", "ERG", "ETC", "ETHW", "NEXA", "PRL", "QUANTUS", "RVN", "XEL"])
        prl = coins["PRL"]  # from the kryptex line, not from the flight sheet
        self.assertEqual(prl["url"], "stratum+ssl://prl-eu.kryptex.network:8048")
        self.assertEqual(prl["user"], "krxY4NG83J/Rig2")
        self.assertEqual(prl["miner"], "krig")
        self.assertEqual(prl["pool_fee_pct"], 3.0)
        self.assertEqual(coins["RVN"]["pool_fee_pct"], 1.0)
        self.assertEqual(coins["RVN"]["url"], "stratum+tcp://rvn.kryptex.network:7031")
        self.assertEqual(coins["RVN"]["miner"], "srbminer")
        self.assertEqual(coins["QUANTUS"]["miner"], "forge")
        self.assertEqual(coins["QUANTUS"]["url"], "stratum+ssl://qtc-eu.kryptex.network:8049")

    def test_pool_line_and_options(self):
        text = "\n".join([
            "kryptex wallet=krxABC coins=PRL fee=1",
            "pool coin=EPIC algo=progpow_epic url=stratum+tcp://epic.pool.com:4000 wallet=WALLET.%WORKER_NAME% "
            "fee=1.5 backup=stratum+tcp://b:1",
            "oc kawpow core=100 mem=2000 pl=300",
            "oc EPIC core_lock=1500 mem=1000,900",
            "option threshold=8 hold=90 autobench=off auto_update=off power_cost=0,18",
        ])
        e = hs.parse_extra(text)
        self.assertEqual(e["oc"], {"kawpow": {"core_offset": "100", "mem_offset": "2000", "pl": "300"}})
        self.assertEqual(e["switch"], {"threshold_pct": "8", "min_hold_minutes": "90", "benchmark": "off",
                                       "power_cost": "0,18"})
        self.assertIs(e["auto_update"], False)
        coins = self.coins(text)
        self.assertEqual(coins["PRL"]["pool_fee_pct"], 1.0)
        self.assertEqual(coins["EPIC"]["user"], "WALLET.Rig2")
        self.assertEqual(coins["EPIC"]["urls"], ["stratum+tcp://epic.pool.com:4000", "stratum+tcp://b:1"])
        self.assertEqual(coins["EPIC"]["oc"], {"core_lock": "1500", "mem_offset": "1000 900"})


    def test_auto_update_interval(self):
        self.assertEqual(hs.update_interval(None), 24 * 3600)
        self.assertEqual(hs.update_interval("on"), 24 * 3600)
        self.assertEqual(hs.update_interval(True), 24 * 3600)
        self.assertEqual(hs.update_interval("off"), 0)
        self.assertEqual(hs.update_interval(False), 0)
        self.assertEqual(hs.update_interval("6h"), 6 * 3600)
        self.assertEqual(hs.update_interval("1,5h"), 5400)
        self.assertEqual(hs.update_interval("2d"), 2 * 86400)
        for bad in ("30m", "0.5h", "weekly", "6"):
            with self.assertRaises(hs.HiveSwitchError):
                hs.update_interval(bad)
        self.assertEqual(hs.parse_extra("option auto_update=12h")["auto_update"], "12h")
        self.assertIs(hs.parse_extra("option auto_update=on")["auto_update"], True)
        with self.assertRaises(hs.HiveSwitchError):
            hs.parse_extra("option auto_update=30m")
        self.assertEqual(hs.fmt_interval(24 * 3600), "daily")
        self.assertEqual(hs.fmt_interval(6 * 3600), "every 6 h")
        self.assertEqual(hs.fmt_interval(2 * 86400), "every 2 days")
    def test_oc_on_coin_line(self):
        coins = self.coins("kryptex wallet=krxABC coins=RVN fee=1; coin RVN core=100 mem=2000,1900 pl=300")
        self.assertEqual(coins["RVN"]["oc"], {"core_offset": "100", "mem_offset": "2000 1900", "pl": "300"})
        self.assertEqual(coins["RVN"]["pool_fee_pct"], 1.0)
        self.assertEqual(sorted(coins), ["RVN"])  # the flight sheet coin is not added

    def test_kryptex_fees_from_table(self):
        coins = self.coins("kryptex wallet=krxABC coins=PRL,RVN,ALPH; coin RVN fee=0.5")
        self.assertEqual(coins["PRL"]["pool_fee_pct"], 3.0)
        self.assertEqual(coins["ALPH"]["pool_fee_pct"], 2.0)
        self.assertEqual(coins["RVN"]["pool_fee_pct"], 0.5)  # a coin line wins
        self.assertEqual(self.coins("kryptex wallet=krxABC coins=PRL fee=1")["PRL"]["pool_fee_pct"], 1.0)
        self.assertEqual(set(hs.KRYPTEX_FEES), set(hs.KRYPTEX_COINS))

    def test_flight_sheet_with_several_pools(self):
        # HiveOS: one URL per line in CUSTOM_URL (rig2, a 2-pool flight sheet)
        fs = dict(self.FS, url="stratum+ssl://fr.pearl.herominers.com:1200\nstratum+ssl://de.pearl.herominers.com:1200")
        c = self.coins("option unit=eur", fs=fs)["PRL"]
        self.assertEqual(c["url"], "stratum+ssl://fr.pearl.herominers.com:1200")
        self.assertEqual(c["urls"], ["stratum+ssl://fr.pearl.herominers.com:1200",
                                     "stratum+ssl://de.pearl.herominers.com:1200"])
        c = self.coins("", fs=dict(self.FS, url=" stratum+ssl://prl-eu.kryptex.network:8048 \n"))["PRL"]
        self.assertEqual(c["urls"][1:], ["stratum+ssl://prl.kryptex.network:8048",
                                         "stratum+ssl://prl-us.kryptex.network:8048"])  # one pool: automatic backups

    def test_flight_sheet_without_pool_lines(self):
        coins = self.coins("oc pearlhash pl=280; option unit=eur")
        self.assertEqual(sorted(coins), ["PRL"])
        self.assertEqual(coins["PRL"]["user"], "krxABC/Rig2")

    def test_old_lines_skipped(self):
        with self.assertLogs("hiveswitch", "WARNING"):
            e = hs.parse_extra("RVN fee=1\nkryptex wallet=krxABC coins=ERG\nnotify daily=08:00")
        self.assertEqual(list(e["coins"]), ["ERG"])
        self.assertEqual(e["ignored"], ["RVN fee=1", "notify daily=08:00"])

    def test_unknown_option_skipped(self):
        # rig2, 2026-12-04: an option of a newer version stopped an older hiveswitch (no mining for 3 min)
        with self.assertLogs("hiveswitch", "WARNING") as logs:
            e = hs.parse_extra("kryptex wallet=krxABC coins=ERG\noption unit=usd future_ban=ZP-X notify_close=5")
        self.assertEqual(e["display"], {"unit": "usd"})
        self.assertEqual(e["notify"], {"close": "5"})
        self.assertEqual(e["unknown_options"], ["future_ban=ZP-X"])
        self.assertIn("option future_ban=ZP-X unknown", "\n".join(logs.output))

    def test_json_still_works(self):
        e = hs.parse_extra('{"coins": {"RVN": {}}, "oc": {"kawpow": {"pl": 300}}}')
        self.assertEqual(e["oc"]["kawpow"]["pl"], 300)
        self.assertEqual(hs.parse_extra("  "), {})

    def test_errors(self):
        for bad in ("oc kawpow speed=9", "oc core=100", "option autobench=maybe",
                    '{"coins": ', "kryptex wallet=krxA", "kryptex coins=RVN", "kryptex wallet=krxA coins=FOO",
                    "kryptex wallet=krxA coins=RVN colour=red", "kryptex wallet=krxA coins=RVN; pool coin=RVN "
                    "algo=kawpow url=stratum+tcp://h:1 wallet=W", "coin RVN fee=1",
                    "kryptex wallet=krxA coins=RVN; coin RVN url=stratum+tcp://x:1",
                    "pool coin=EPIC algo=progpow_epic url=stratum+tcp://epic.pool.com:4000",
                    "pool coin=EPIC url=stratum+tcp://h:1 wallet=W", "option notify=maybe",
                    "option notify_daily=25:00", "option unit=yen", "zpool wallet=R"):
            with self.assertRaises((hs.HiveSwitchError, ValueError), msg=bad):
                hs.parse_extra(bad)


class UpdateOnBadConfig(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.saved = (hs.DATA_DIR, hs.self_update, hs.restart_self, hs.hive_message)
        hs.DATA_DIR = self.tmp
        self.calls = []
        hs.self_update = lambda state, path, now: self.calls.append("update") or self.updated
        hs.restart_self = lambda: self.calls.append("restart")
        hs.hive_message = lambda *a: None

    def tearDown(self):
        hs.DATA_DIR, hs.self_update, hs.restart_self, hs.hive_message = self.saved

    def run_main(self, extra):
        import json
        cfg = os.path.join(self.tmp, "config.json")
        with open(cfg, "w") as f:
            json.dump({"flight_sheet": {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krx/w",
                                        "algo": "pearlhash"}, "extra": extra, "meta": ""}, f)
        return hs.main(["--config", cfg, "--api-port", "0"])

    def test_unreadable_config_tries_update(self):
        self.updated = True
        self.run_main("option unit=parsec")
        self.assertEqual(self.calls, ["update", "restart"])

    def test_no_update_available(self):
        self.updated = False
        self.assertEqual(self.run_main("option unit=parsec"), 1)
        self.assertEqual(self.calls, ["update"])

    def test_auto_update_off_respected(self):
        self.updated = True
        self.assertEqual(self.run_main("option unit=parsec; option auto_update=off"), 1)
        self.assertEqual(self.calls, [])


class NewMiners(unittest.TestCase):
    # shapes captured on Rig2 (Rigel 1.23.2, lolMiner 1.98a), values changed to non-zero
    RIGEL = {"name": "Rigel", "version": "1.23.2", "algorithm": "kawpow",
             "devices": [{"id": i, "selected": True, "pci_address": bus,
                          "monitoring_info": {"core_temperature": 50 + i, "fan_speed": 80, "power_usage": 280.0},
                          "hashrate": {"kawpow": 45.0e6}, "solution_stat": {"kawpow": {"accepted": 3}}}
                         for i, bus in enumerate(["03:0", "04:0", "22:0", "23:0"])],
             "solution_stat": {"kawpow": {"accepted": 12, "rejected": 1, "invalid": 0}},
             "hashrate": {"kawpow": 180.0e6}, "pool_hashrate": {"kawpow": 0.0}}
    LOL = {"Workers": [{"Index": i, "PCIE_Address": bus} for i, bus in enumerate(["3:0", "4:0", "34:0", "35:0"])],
           "Num_Algorithms": 1,
           "Algorithms": [{"Algorithm": "Etchash", "Performance_Unit": "Mh/s", "Performance_Factor": 1000000,
                           "Total_Performance": 388.0, "Total_Accepted": 7, "Total_Rejected": 0,
                           "Worker_Performance": [97.0, 97.0, 97.0, 97.0]}]}

    def test_rigel_stats(self):
        khs, st = hs.parse_rigel_stats(self.RIGEL)
        self.assertAlmostEqual(khs, 180000.0)
        self.assertEqual(st["hs"], [45000.0] * 4)
        self.assertEqual(st["bus_numbers"], [3, 4, 34, 35])  # hex pci_address -> decimal
        self.assertEqual(st["temp"], [50, 51, 52, 53])
        self.assertEqual(st["ar"], [12, 1])

    def test_lolminer_stats(self):
        khs, st = hs.parse_lolminer_stats(self.LOL)
        self.assertAlmostEqual(khs, 388000.0)
        self.assertEqual(st["hs"], [97000.0] * 4)
        self.assertEqual(st["bus_numbers"], [3, 4, 34, 35])  # already decimal
        self.assertEqual(st["ar"], [7, 0])

    def test_zero_hashrate_shapes(self):
        self.assertEqual(hs.parse_rigel_stats({"algorithm": "kawpow", "devices": [], "hashrate": {}})[0], 0.0)
        self.assertEqual(hs.parse_lolminer_stats({"Algorithms": [{}]})[0], 0.0)

    def test_args(self):
        job = {"key": "QUAI", "algo": "kawpow", "url": "de.quai.herominers.com:1185", "user": "W", "pass": "x"}
        a = hs.rigel_args(job, 40211)
        self.assertEqual(a[:4], ["-a", "kawpow", "-o", "stratum+tcp://de.quai.herominers.com:1185"])
        self.assertIn("--no-watchdog", a)
        self.assertEqual(a[a.index("--coin") + 1], "quai")
        self.assertNotIn("-p", a)
        job = {"key": "NEXA", "algo": "nexapow", "url": "stratum+ssl://nexa.kryptex.network:8026", "user": "krx/r"}
        a = hs.lolminer_args(job, 40211)
        self.assertEqual(a[:4], ["--algo", "NEXA", "--pool", "nexa.kryptex.network:8026"])
        self.assertEqual(a[a.index("--tls") + 1], "on")
        self.assertEqual(a[a.index("--watchdog") + 1], "exit")

    def test_miner_selection(self):
        fs = {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krxABC/%WORKER_NAME%", "algo": "pearlhash"}
        saved = hs.has_nvidia
        try:
            hs.has_nvidia = lambda: True
            coins = hs.build_coins({"flight_sheet": fs, "extra": hs.parse_extra("kryptex wallet=krxABC coins=PRL,ALPH,NEXA,RVN"),
                                    "meta_coin": "PRL"}, "R")
            self.assertEqual({k: c["miner"] for k, c in coins.items()},
                             {"PRL": "krig", "ALPH": "rigel", "NEXA": "rigel", "RVN": "srbminer"})
            hs.has_nvidia = lambda: False  # AMD rig: Rigel is NVIDIA only
            coins = hs.build_coins({"flight_sheet": fs, "extra": hs.parse_extra("kryptex wallet=krxABC coins=ALPH"),
                                    "meta_coin": "PRL"}, "R")
            self.assertEqual(coins["ALPH"]["miner"], "lolminer")
        finally:
            hs.has_nvidia = saved


class Zpool(unittest.TestCase):
    STATUS = {"kawpow": {"name": "kawpow", "port": 1325, "ssl_port": 51325, "fees": 1, "estimate_current": "0.00007519",
                         "estimate_last24h": "0.00008994", "mbtc_mh_factor": 1000},
              "firopow": {"name": "firopow", "port": 1326, "fees": 1, "estimate_current": "0.00000000",
                          "estimate_last24h": "0.00000000", "mbtc_mh_factor": 1000},
              "scrypt": {"name": "scrypt", "port": 3433, "fees": 1, "estimate_last24h": "0.1", "mbtc_mh_factor": 1}}

    def setUp(self):
        self.saved = hs.has_nvidia
        hs.has_nvidia = lambda: True

    def tearDown(self):
        hs.has_nvidia = self.saved

    def test_config_line(self):
        e = hs.parse_extra("zpool wallet=RAddr pay=RVN region=us algos=kawpow,firopow")
        self.assertEqual(e["zpool"], {"address": "RAddr", "currency": "RVN", "region": "us",
                                      "algos": ["kawpow", "firopow"]})
        for bad in ("zpool", "zpool bc1q", "zpool wallet=R", "zpool pay=RVN", "zpool wallet=a pay=RVN b",
                    "zpool wallet=a pay=RVN speed=1"):
            with self.assertRaises(hs.HiveSwitchError):
                hs.parse_extra(bad)

    def test_coins(self):
        coins = hs.zpool_coins({"address": "RAddr", "currency": "RVN"}, self.STATUS, "Rig2")
        self.assertEqual(sorted(coins), ["ZP-FIROPOW", "ZP-KAWPOW"])  # scrypt: no GPU miner
        c = coins["ZP-KAWPOW"]
        self.assertEqual(c["url"], "stratum+tcp://kawpow.eu.mine.zpool.ca:1325")  # default region eu
        self.assertEqual((c["user"], c["pass"], c["miner"]), ("RAddr", "c=RVN,ID=Rig2", "srbminer"))
        self.assertEqual(hs.zpool_coins({"address": "b"}, self.STATUS, "R")["ZP-KAWPOW"]["pass"], "c=BTC,ID=R")
        only = hs.zpool_coins({"address": "x", "algos": ["firopow"]}, self.STATUS, "R")
        self.assertEqual(list(only), ["ZP-FIROPOW"])

    def test_revenue_units(self):
        # BTC/day per mbtc_mh_factor MH/s, last 24 h estimate, minus the pool fee
        rev = hs.zpool_revenue(self.STATUS["kawpow"], 181e6)
        self.assertAlmostEqual(rev, 0.00008994 * 181 / 1000 * 0.99)
        self.assertEqual(hs.zpool_revenue(self.STATUS["firopow"], 1e6), 0.0)
        self.assertIsNone(hs.zpool_revenue({"estimate_last24h": "n/a"}, 1e6))


class DaemonZpool(unittest.TestCase):
    def setUp(self):
        import json
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.saved = (hs.DATA_DIR, hs.http_get_json, hs.has_nvidia, hs.gpu_signature)
        hs.DATA_DIR = self.tmp
        hs.has_nvidia = lambda: True
        hs.gpu_signature = lambda: ""
        self.zpool_up = True

        def fake_get(url, timeout=20):
            if "zpool" in url:
                if not self.zpool_up:
                    raise OSError("down")
                return Zpool.STATUS
            return {"coins": {"Pearl": {"tag": "PRL", "algorithm": "Pearl", "nethash": 1e18, "block_time": 60,
                                        "block_reward": 10, "exchange_rate": 1e-6, "lagging": False}}}
        hs.http_get_json = fake_get
        cfg = os.path.join(self.tmp, "config.json")
        with open(cfg, "w") as f:
            json.dump({"flight_sheet": {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krx/w",
                                        "algo": "pearlhash"}, "extra": "kryptex wallet=krx/w coins=PRL\nzpool wallet=RAddr pay=RVN",
                       "meta": '{"custom": {"coin": "PRL"}}'}, f)
        self.cfg = cfg

    def tearDown(self):
        hs.DATA_DIR, hs.http_get_json, hs.has_nvidia, hs.gpu_signature = self.saved

    def write_extra(self, extra):
        with open(self.cfg) as f:
            raw = json.load(f)
        raw["extra"] = extra
        with open(self.cfg, "w") as f:
            json.dump(raw, f)

    def test_verthash_needs_its_data_file(self):
        status = dict(Zpool.STATUS, verthash={"name": "verthash", "port": 6144, "fees": 1,
                                              "estimate_last24h": "0.0001", "mbtc_mh_factor": 1})
        with mock.patch.object(Zpool, "STATUS", status):
            with self.assertLogs(hs.log, "INFO") as logs:
                d = hs.Daemon(self.cfg, 0)
            self.assertNotIn("ZP-VERTHASH", d.coins)  # not supported without the option
            self.assertIn("option verthash_dat=", "\n".join(logs.output))
            dat = os.path.join(self.tmp, "verthash.dat").replace(os.sep, "/")  # shlex: no backslashes
            self.write_extra("kryptex wallet=krx/w coins=PRL\nzpool wallet=RAddr pay=RVN\noption verthash_dat=" + dat)
            self.assertNotIn("ZP-VERTHASH", hs.Daemon(self.cfg, 0).coins)  # the file is missing
            open(dat, "w").close()
            d = hs.Daemon(self.cfg, 0)
            self.assertEqual(d.coins["ZP-VERTHASH"]["extra_args"], ["--verthash-dat-path", dat])
            self.assertIn("--verthash-dat-path", hs.MINERS["srbminer"]["args"](d.job("ZP-VERTHASH"), 4000))

    def test_ban(self):
        d0 = hs.Daemon(self.cfg, 0)
        zp = sorted(k for k in d0.coins if k.startswith("ZP-"))
        self.assertGreater(len(zp), 1)
        self.write_extra("kryptex wallet=krx/w coins=PRL,RVN\nzpool wallet=RAddr pay=RVN\n"
                         "option ban=%s,rvn,NOPE" % zp[0].lower())
        with self.assertLogs(hs.log, "WARNING") as logs:
            d = hs.Daemon(self.cfg, 0)
        self.assertNotIn(zp[0], d.coins)
        self.assertNotIn("RVN", d.coins)
        self.assertIn("PRL", d.coins)
        self.assertIn(zp[1], d.coins)
        d.refresh_zpool()  # zpool algos added later stay banned
        self.assertNotIn(zp[0], d.coins)
        self.assertIn("NOPE matches no coin", "\n".join(logs.output))
        rows = {l.split()[0]: l for l in d.bench_status_text().splitlines() if l.strip()}
        self.assertIn("banned (option ban)", rows[zp[0]])  # still listed
        self.assertIn("banned (option ban)", rows["RVN"])
        self.assertNotIn("banned", rows["PRL"])
        self.write_extra("kryptex wallet=krx/w coins=PRL\noption ban=PRL")
        with self.assertRaises(hs.HiveSwitchError):
            hs.Daemon(self.cfg, 0)

    def test_notify_and_unit_read_from_config(self):
        with open(self.cfg) as f:
            raw = json.load(f)
        raw["extra"] = ("kryptex wallet=krx/w coins=PRL\nzpool wallet=RAddr pay=RVN\n"
                        "option notify_switch=off notify_daily=07:30 unit=eur period=h power_cost=0,21€")
        with open(self.cfg, "w") as f:
            json.dump(raw, f)
        d = hs.Daemon(self.cfg, 0)
        self.assertEqual((d.units.unit, d.units.period, d.units.fiat), ("eur", "h", "eur"))
        self.assertFalse(d.notify["switch"])
        self.assertTrue(d.notify["top"])
        self.assertEqual(d.notify["daily"], (7, 30))
        self.assertAlmostEqual(d.power_cost, 0.21)

    def test_zpool_coins_and_revenue(self):
        d = hs.Daemon(self.cfg, 0)
        self.assertEqual(sorted(d.coins), ["PRL", "ZP-FIROPOW", "ZP-KAWPOW"])
        d.state["measured"]["ZP-KAWPOW"] = {"hs": 181e6, "n": d.MIN_SAMPLES, "t": 1e12, "oc": "stock"}
        d.state["measured"]["PRL"] = {"hs": 505e12, "n": d.MIN_SAMPLES, "t": 1e12, "oc": "hive"}
        revs = d.revenues()
        self.assertAlmostEqual(revs["ZP-KAWPOW"], hs.zpool_revenue(Zpool.STATUS["kawpow"], 181e6) * (1 - 0.85 / 100))  # SRBMiner fee
        self.assertIn("PRL", revs)
        # too many failed benchmarks: autobanned, out of the ranking even with an older measurement
        d.state["bench_failed"] = {"ZP-KAWPOW": {"n": d.BENCH_MAX_FAILS, "t": 1e12, "pool": d.bench_pool("ZP-KAWPOW")}}
        self.assertNotIn("ZP-KAWPOW", d.revenues())
        d.state["bench_failed"]["ZP-KAWPOW"]["pool"] = "another pool"  # its pool or wallet changed: back in
        self.assertIn("ZP-KAWPOW", d.revenues())

    def test_unmeasured_coin_messages(self):
        d = hs.Daemon(self.cfg, 0)
        d.state["current"] = "PRL"  # mined, its measurement was reset (OC changed): no bench advice
        with self.assertLogs(hs.log, "INFO") as cm:
            d.revenues()
        text = "\n".join(cm.output)
        self.assertIn("PRL: measuring its hashrate while it mines (30 min", text)
        self.assertNotIn("--bench PRL", text)
        self.assertIn("ZP-KAWPOW: no hashrate configured or measured, skipped (benchmark it: "
                      "hiveswitch.py --bench ZP-KAWPOW", text)

    def test_zpool_down_at_start(self):
        self.zpool_up = False
        d = hs.Daemon(self.cfg, 0)
        self.assertEqual(list(d.coins), ["PRL"])
        self.zpool_up = True
        d.revenues()  # retried at the next profitability check
        self.assertIn("ZP-KAWPOW", d.coins)


class OcTune(unittest.TestCase):
    BASE = {"core_offset": "180", "core_lock": "1875", "mem_lock": "810", "pl": "280"}

    def run_tuner(self, ceilings, flat_at=None):
        """Simulated GPUs: hashrate proportional to the clock, a GPU error above its ceiling,
        no gain above flat_at (power capped)."""
        tu = hs.OcTuner(self.BASE, len(ceilings))
        for _ in range(60):
            bad = {i for i, c in enumerate(tu.cur) if c > ceilings[i]}
            rates = [min(c, flat_at or c) * 1e8 for c in tu.cur]
            action = tu.result(rates, bad, "GPU error" if bad else None)
            if action != "next":
                return tu, action
        self.fail("no end")

    def test_climbs_and_keeps_a_margin(self):
        tu, action = self.run_tuner([1875, 1920, 1905, 1960])
        self.assertEqual(action, "done")
        self.assertEqual(tu.field, "core_lock")
        # failure one step above the last stable value -> one step below it
        self.assertEqual(tu.good, [1860, 1905, 1890, 1935])
        self.assertEqual(hs.oc_line("pearlhash", tu.final_oc()),
                         "oc pearlhash core=180 core_lock=1860,1905,1890,1935 mem_lock=810 pl=280")
        self.assertEqual(tu.final_oc()["pl"], "280")  # power limit never changed

    def test_no_gain_stops_without_margin(self):
        tu, action = self.run_tuner([2100, 2100], flat_at=1905)
        self.assertEqual(action, "done")
        self.assertEqual(tu.good, [1905, 1905])
        self.assertIn("no gain at 1920", tu.summary()[0])

    def test_max_steps(self):
        tu, action = self.run_tuner([3000])
        self.assertEqual(tu.good, [1875 + 10 * 15])
        self.assertEqual(action, "done")

    def test_keep_gpu_at_its_start(self):
        base = dict(self.BASE, core_lock="1860 1875 1875 1875")
        tu = hs.OcTuner(base, 4, keep=[0])
        ceilings = [1860, 1920, 1905, 1960]
        for _ in range(60):
            bad = {i for i, c in enumerate(tu.cur) if c > ceilings[i]}
            action = tu.result([c * 1e8 for c in tu.cur], bad, "GPU error" if bad else None)
            self.assertEqual(tu.cur[0], 1860)
            if action != "next":
                break
        self.assertEqual(action, "done")
        self.assertEqual(tu.good, [1860, 1905, 1890, 1935])
        self.assertIn("kept at 1860", tu.summary()[0])
        # a GPU error on the kept GPU is reported, never lowers it; an unattributed one in
        # validation blames the others only
        tu = hs.OcTuner(self.BASE, 2, keep=[0], max_steps=1)
        tu.result([1.0, 1.0])
        self.assertEqual(tu.cur, [1875, 1890])
        tu.result([1.0, 1.1], {0}, "GPU error")
        self.assertEqual(tu.good, [1875, 1890])
        self.assertIn("kept at 1875, GPU error", tu.why[0])
        self.assertEqual(tu.phase, "validate")
        tu.result([None, None], (), "miner exited")  # retried once
        tu.result([None, None], (), "miner exited")
        self.assertEqual(tu.good, [1875, 1875])

    def test_stale_shares_do_not_fail_a_step(self):
        d = hs.Daemon.__new__(hs.Daemon)
        r = {"acc": 100, "rej": 0}
        self.assertFalse(d.tune_rejects_failed(r, 300, 2))   # 2 stale in 200 shares: normal
        self.assertFalse(d.tune_rejects_failed(r, 600, 3))   # 3 in 503: 0.6 %
        self.assertTrue(d.tune_rejects_failed(r, 140, 3))    # 3 in 43: 7 %
        self.assertFalse(d.tune_rejects_failed({"acc": None, "rej": None}, 140, 5))
        self.assertTrue(d.tune_rejects_failed({"acc": None, "rej": 0}, None, 3))  # no accepted count

    def test_request_tune_keep(self):
        d = hs.Daemon.__new__(hs.Daemon)
        d.coins = {"PRL": {"algo": "pearlhash"}}
        d.tune = d.tune_request = None
        note = d.request_tune("prl", 280, keep="0, 2")
        self.assertEqual(d.tune_request["keep"], [0, 2])
        self.assertIn("GPU 0,2 kept", note)
        d.tune_request = None
        with self.assertRaises(hs.HiveSwitchError):
            d.request_tune("prl", 280, keep="x")

    def test_unstable_start_aborts(self):
        tu = hs.OcTuner(self.BASE, 2)
        self.assertEqual(tu.result([1.0, 1.0], {1}, "GPU error"), "abort")
        self.assertIn("starting OC", tu.error)

    def test_unattributed_failure_retried_once_then_blamed(self):
        tu = hs.OcTuner(self.BASE, 2)
        tu.result([1.0, 1.0])
        self.assertEqual(tu.cur, [1890, 1890])
        self.assertEqual(tu.result([None, None], (), "miner exited"), "next")
        self.assertEqual(tu.cur, [1890, 1890])  # same step again
        tu.result([None, None], (), "miner exited")
        self.assertEqual(tu.good, [1860, 1860])
        self.assertEqual(tu.phase, "validate")

    def test_validation_failure_steps_down(self):
        tu = hs.OcTuner(self.BASE, 1, max_steps=1)
        tu.result([1.0])
        tu.result([1.1])  # 1890 ok, max steps reached -> validate 1890
        self.assertEqual(tu.phase, "validate")
        self.assertEqual(tu.result([None], {0}, "GPU error"), "next")
        self.assertEqual(tu.cur, [1875])
        self.assertEqual(tu.result([1.0]), "done")

    def test_core_offset_and_mem(self):
        self.assertEqual(hs.OcTuner({"core_offset": "100", "mem_offset": "2000"}, 1).field, "core_offset")
        tu = hs.OcTuner({"core_offset": "100", "mem_offset": "2000"}, 1, "mem")
        self.assertEqual((tu.field, tu.step, tu.start), ("mem_offset", 100, [2000]))

    def test_per_gpu_hashrate_and_xid_bus(self):
        st = {"hs": [125.3e9, 126.4e9, 126.3e9, 126.8e9], "hs_units": "khs", "bus_numbers": [3, 4, 34, 35]}
        self.assertEqual(hs.per_gpu_hashrate(st, [3, 4, 0x22, 0x23]), [125.3e12, 126.4e12, 126.3e12, 126.8e12])
        self.assertEqual(hs.per_gpu_hashrate(dict(st, bus_numbers=[34, 35, 3, 4]), [3, 4, 34, 35])[0], 126.3e12)
        self.assertEqual(hs.per_gpu_hashrate({"khs": 1}, [3]), [None])
        self.assertEqual(hs.xid_bus("0000:22:00"), 0x22)

    def test_request_needs_power_limit(self):
        d = hs.Daemon.__new__(hs.Daemon)
        d.coins = {"PRL": {"algo": "pearlhash"}}
        d.tune, d.tune_request = None, None
        with self.assertRaises(hs.HiveSwitchError):
            d.request_tune("PRL", None)
        with self.assertRaises(hs.HiveSwitchError):
            d.request_tune("PRL", "900")
        with self.assertRaises(hs.HiveSwitchError):
            d.request_tune("XYZ", "280")
        self.assertIn("pl 280 W", d.request_tune("prl", "280"))
        self.assertEqual(d.tune_request, {"key": "PRL", "pl": 280, "what": "core", "step": None, "minutes": 3,
                                          "validate": 30, "keep": [], "goal": "perf", "start": "oc"})
        with self.assertRaises(hs.HiveSwitchError):
            d.request_tune("PRL", "280")  # already queued

    def test_step_and_minutes(self):
        d = hs.Daemon.__new__(hs.Daemon)
        d.coins = {"PRL": {"algo": "pearlhash"}}
        d.tune, d.tune_request = None, None
        for bad in ({"step": "0"}, {"step": "5"}, {"step": "20"}, {"minutes": "x"}, {"validate": "1"}):
            with self.assertRaises(hs.HiveSwitchError):
                d.request_tune("PRL", "280", **bad)
        d.request_tune("PRL", "280", what="mem", step="10")  # memory: no 15 MHz rule
        d.tune_request = None
        d.request_tune("PRL", "280", step="30", minutes="5", validate="60")
        self.assertEqual((d.tune_request["step"], d.tune_request["minutes"], d.tune_request["validate"]),
                         (30, 5, 60))
        tu = hs.OcTuner(self.BASE, 1, step=10)
        tu.result([1.0])
        self.assertEqual(tu.cur, [1885])

    def test_report(self):
        self.assertIn("No OC tuning yet", hs.tune_report(None))
        self.assertIn("ended, nvidia-smi gives no GPU", hs.tune_report({"coin": "PRL", "t": 1, "error":
                                                                         "nvidia-smi gives no GPU"}))
        tu, _ = OcTune.run_tuner(self, [1875, 1920])
        steps = [{"t": 1000, "phase": "base", "values": [1875, 1875], "hs": [125.3e12, 126.4e12], "w": [270, 271],
                  "temp": [53, 58], "mhz": [1875, 1875], "event": None, "bad": []},
                 {"t": 1300, "phase": "climb", "values": [1890, 1890], "hs": [None, 127.4e12], "w": [None, 275],
                  "temp": [None, 59], "mhz": [None, 1890], "event": "GPU error", "bad": [0]}]
        rec = {"coin": "PRL", "algo": "pearlhash", "started": 1000, "t": 5000, "minutes": 67, "pl": "280",
               "field": tu.field, "step": 15, "step_minutes": 3, "validate_minutes": 30, "buses": [3, 0x22],
               "start": tu.start, "final": tu.good, "first_hs": [125.3e12, 126.4e12], "best_hs": [124.3e12, 128.4e12],
               "states": tu.state, "why": tu.why, "steps": steps, "line": hs.oc_line("pearlhash", tu.final_oc())}
        text = hs.tune_report(rec)
        self.assertIn("Put in Extra config (one line):\n  oc pearlhash core=180 core_lock=1860,1905 mem_lock=810 pl=280", text)
        self.assertIn("GPU0  03:00  1875   1860", text)
        self.assertIn("(-0.8 %), GPU error at 1890", text)
        self.assertIn("22:00", text)
        self.assertIn("climb - GPU error on GPU 0", text)
        self.assertIn("  GPU0 1890 / ? MHz  no hashrate  ? W  ? C  <- failed", text)
        self.assertIn("  GPU1 1890 / 1890 MHz  127.40 TH/s  275 W  59 C", text)
        self.assertLess(text.index("climb - GPU error"), text.index("base"))  # newest first
        short = hs.tune_report(rec, last=1)  # hs --tune-status: the last steps only
        self.assertIn(", the last 1 of 2 (all: hs --tune-status --all)", short)
        self.assertNotIn("  GPU0 1875 / 1875 MHz", short)
        # automatic tuning: no first/best hashrate recorded, taken from the steps; one stage item per line
        auto = dict(rec, what="auto", profile={"kind": "power", "core": 0.004},
                    stages=[["lower core", ["GPU0 core_lock 1860 -> 1860 (+0.0 %)", "GPU1 no gain at 1860"]]])
        text = hs.tune_report(auto)
        self.assertIn("hashrate first step -> latest", text)
        self.assertIn("125.30 TH/s -> 125.30 TH/s", text)  # GPU0 failed later: its latest measure
        self.assertIn("126.40 TH/s -> 127.40 TH/s", text)
        self.assertIn("  lower core:\n    GPU0 core_lock 1860 -> 1860 (+0.0 %)\n    GPU1 no gain at 1860", text)
        self.assertIn("the algo needs power (neither clock helps)\n  (core +0.4 %", text)

    def test_cli_requires_pl(self):
        self.assertEqual(hs.main(["--tune", "PRL"]), 2)


class SimGpus(object):
    """GPUs for the tuning v2 tests. kind "memory": hashrate follows the memory clock; "core": the
    core clock. Power = 60 + 0.1 W/MHz of core + 0.01 W/MHz of memory; above the power limit the
    core clock is cut (power capped). A GPU error above core_max or mem_max."""

    def __init__(self, kind, n=2, core_max=2100, mem_max=10500):
        self.kind, self.n, self.core_max, self.mem_max = kind, n, core_max, mem_max

    def run(self, oc):
        norm = hs.normalize_oc(oc)
        val = lambda f, i: int(norm[f].split()[min(i, len(norm[f].split()) - 1)])
        hsr, w, mhz, bad, capped = [], [], [], set(), []
        for i in range(self.n):
            core = val("core_lock", i) or 1800 + val("core_offset", i)
            mem = val("mem_lock", i) or 9500 + val("mem_offset", i)
            pl = val("pl", i) or 320
            watts = 60 + 0.1 * core + 0.01 * mem
            if watts > pl:  # power cap: the core clock drops until it fits
                core -= (watts - pl) / 0.1
                watts = pl
            if core > self.core_max or mem > self.mem_max:
                bad.add(i)
            hsr.append((mem if self.kind == "memory" else core) * 1e4)
            w.append(watts)
            mhz.append(core)
            capped.append(1.0 if watts >= pl else 0.0)
        return hsr, w, mhz, bad, capped

    def tune(self, tu, rounds=200):
        for _ in range(rounds):
            hsr, w, mhz, bad, capped = self.run(tu.oc())
            action = tu.result(hsr, bad, "GPU error" if bad else None, w=w, mhz=mhz,
                               extra={"pcap": capped, "memutil": [50] * self.n})
            if action != "next":
                return action
        raise AssertionError("no end")


class AutoTune(unittest.TestCase):
    STOCK = {"pl": "300"}

    def test_tune_label(self):
        tu = hs.AutoTuner(self.STOCK, 2, "perf")
        fake = type("D", (), {})()
        fake.tune = {"tuner": tu, "steps": [{}], "validate_sec": 1800, "round": {"started": 1000}}
        self.assertEqual(hs.Daemon.tune_label(fake, 1100), "tune probe #2")  # HiveOS miner line
        tu.stage_name, tu.phase = "raise core", "climb"
        fake.tune["steps"] = [{}] * 6
        self.assertEqual(hs.Daemon.tune_label(fake, 1100), "tune raise core #7")
        climb = hs.OcTuner(self.STOCK, 2, "core", step=30, fine=15)
        tu.stage = climb
        self.assertEqual(hs.Daemon.tune_label(fake, 1100), "tune raise core #7")  # coarse steps
        climb.gstep[0] = 15
        self.assertEqual(hs.Daemon.tune_label(fake, 1100), "tune raise core #7")  # GPU 1 still coarse
        climb.state[1] = "failed"
        self.assertEqual(hs.Daemon.tune_label(fake, 1100), "tune raise core fine #7")
        tu.stage_name, tu.phase = "validate", "validate"
        self.assertEqual(hs.Daemon.tune_label(fake, 1000 + 12 * 60 + 5), "tune validate 12/30m")
        manual = hs.OcTuner({"core_lock": "1875", "pl": "280"}, 2)
        fake.tune["tuner"] = manual
        self.assertEqual(hs.Daemon.tune_label(fake, 1100), "tune core_lock #7")

    def test_memory_algo_perf(self):
        sim = SimGpus("memory")
        tu = hs.AutoTuner(self.STOCK, 2, "perf")
        self.assertEqual(sim.tune(tu), "done")
        self.assertEqual(tu.profile["kind"], "memory")
        self.assertEqual([n for n, _ in tu.stages], ["probe", "raise mem", "lower core", "validate"])
        tu2 = hs.AutoTuner(self.STOCK, 2, "perf")
        for _ in range(3):  # the 3 probe rounds
            hsr, w, mhz, bad, capped = sim.run(tu2.oc())
            tu2.result(hsr, bad, None, w=w, mhz=mhz, extra={"pcap": capped, "memutil": [50] * 2})
        self.assertEqual((tu2.stage_name, tu2.phase), ("raise mem", "climb"))  # its base came from the probe
        final = hs.normalize_oc(tu.final_oc())
        self.assertGreater(int(final["mem_offset"]), 500)          # memory raised
        self.assertLessEqual(9500 + int(final["mem_offset"]), sim.mem_max)
        self.assertTrue(0 < int(final["core_lock"].split()[0]) < 1800)  # core locked lower: fewer watts
        start, end = sim.run(self.STOCK), sim.run(tu.final_oc())
        self.assertGreater(sum(end[0]), sum(start[0]) * 1.05)
        self.assertLess(sum(end[1]), sum(start[1]))

    def test_core_algo_perf(self):
        base = {"core_offset": "180", "core_lock": "1875", "mem_lock": "810", "pl": "300"}
        sim = SimGpus("core", core_max=1950)
        tu = hs.AutoTuner(base, 2, "perf")
        self.assertEqual(sim.tune(tu), "done")
        self.assertEqual(tu.profile["kind"], "core")
        self.assertEqual([n for n, _ in tu.stages], ["probe", "raise core", "validate"])
        final = hs.normalize_oc(tu.final_oc())
        self.assertEqual(final["mem_lock"], "810")                   # memory left low
        self.assertGreater(int(final["core_lock"]), 1875)
        self.assertLessEqual(int(final["core_lock"]), 1950)
        self.assertIn("profile: core", "\n".join(tu.summary()))

    def test_eco_lowers_the_power_limit(self):
        sim = SimGpus("core")
        base = {"core_lock": "1875", "mem_lock": "810", "pl": "300"}
        # profit after electricity: a hashrate unit is worth little against a watt
        tu = hs.AutoTuner(base, 2, "eco", eco_score=lambda h, w: h * 1e-6 - w * 0.2)
        self.assertEqual(sim.tune(tu), "done")
        self.assertIn("lower pl", [n for n, _ in tu.stages])
        self.assertNotIn("lower mem", [n for n, _ in tu.stages])  # electricity price unknown (priced False)
        self.assertLessEqual(int(hs.normalize_oc(tu.final_oc())["core_lock"]), 1875)  # watts cost more than they bring
        self.assertLess(int(hs.normalize_oc(tu.final_oc())["pl"]), 300)

    def test_steps_decrease_and_no_step_cap(self):
        # core-bound GPUs that fail above 2000 MHz: 30 MHz steps, then 15, up to the limit (no 10-step cap)
        sim = SimGpus("core", core_max=2000)
        base = {"core_lock": "1350", "mem_lock": "810", "pl": "400"}
        tu = hs.AutoTuner(base, 2, "perf")
        self.assertEqual(sim.tune(tu, rounds=400), "done")
        final = int(hs.normalize_oc(tu.final_oc())["core_lock"].split()[0])
        self.assertTrue(1965 <= final <= 1985, final)  # one fine step (15) below the last stable value
        steps = [x for x in tu.tuners if x.field == "core_lock" and x.direction > 0][0]
        self.assertEqual((steps.step, steps.fine), (30, 15))
        self.assertGreater(steps.steps[0], 10)

    def test_temperature_stops_the_climb(self):
        tu = hs.OcTuner({"core_lock": "1500", "pl": "300"}, 2, "core", step=30, fine=15, max_steps=None)
        self.assertEqual(tu.result([1e8, 1e8], w=[200, 200]), "next")           # base
        self.assertEqual(tu.result([1.1e8, 1.1e8], w=[210, 210], temp=[71, 60]), "next")
        self.assertEqual(tu.gstep, [15, 30])  # GPU0 hot: fine steps only
        self.assertEqual(tu.result([1.2e8, 1.2e8], w=[220, 220], temp=[76, 60]), "next")
        self.assertEqual((tu.state[0], tu.good[0]), ("max", 1530))  # 75 C reached: the hot step is not kept
        self.assertIn("76 C", tu.why[0])

    def test_hint_from_another_algo(self):
        # GPU0 failed at +1400 on another algo: from +1000 on, 100 MHz steps only
        tu = hs.OcTuner({"mem_offset": "800", "pl": "300"}, 2, "mem", step=200, fine=100, max_steps=None,
                        near=[1400, None])
        tu.result([1e8, 1e8])
        self.assertEqual(tu.cur, [1000, 1000])
        tu.result([1.1e8, 1.1e8])
        self.assertEqual(tu.cur, [1100, 1200])

    def test_time_budget_goes_to_validation(self):
        sim = SimGpus("core", core_max=2100)
        tu = hs.AutoTuner({"core_lock": "1350", "mem_lock": "810", "pl": "400"}, 2, "perf")
        for _ in range(6):  # probe, then a few climbing steps
            hsr, w, mhz, bad, capped = sim.run(tu.oc())
            tu.result(hsr, bad, None, w=w, mhz=mhz, extra={"pcap": capped, "memutil": [50] * 2})
        self.assertEqual(tu.stage_name, "raise core")
        tu.time_up()
        hsr, w, mhz, bad, capped = sim.run(tu.oc())
        self.assertEqual(tu.result(hsr, bad, None, w=w, mhz=mhz), "next")
        self.assertEqual(tu.stage_name, "validate")
        self.assertIn("time budget", "\n".join(tu.summary()))

    def test_lower_mem_only_with_the_electricity_price(self):
        base = {"core_lock": "1500", "mem_offset": "1500", "pl": "300"}
        score = lambda h, w: h * 1e-6 - w * 0.2
        for priced in (False, True):
            sim = SimGpus("core", core_max=2000, mem_max=12000)
            tu = hs.AutoTuner(base, 2, "eco", eco_score=score, priced=priced)
            self.assertEqual(sim.tune(tu, rounds=400), "done")
            names = [n for n, _ in tu.stages]
            self.assertEqual("lower mem" in names, priced)
        self.assertLess(int(hs.normalize_oc(tu.final_oc())["mem_offset"].split()[0]), 1500)
        self.assertGreaterEqual(int(hs.normalize_oc(tu.final_oc())["mem_offset"].split()[0]), 0)  # never below stock

    def test_power_capped_locks_the_memory_low(self):
        # core-bound GPUs held back by the power limit (PRL at 280 W on rig2): the memory locked at
        # 810 frees watts for the core
        sim = SimGpus("core", core_max=2100)
        tu = hs.AutoTuner({"pl": "250"}, 2, "perf", mem_locks=[9251, 5001, 810])
        self.assertEqual(sim.tune(tu, rounds=400), "done")
        self.assertTrue(tu.profile["power_capped"])
        self.assertEqual([n for n, _ in tu.stages][:2], ["probe", "lock mem low"])
        final = hs.normalize_oc(tu.final_oc())
        self.assertEqual(final["mem_lock"], "810")
        self.assertGreater(sum(sim.run(tu.final_oc())[0]), sum(sim.run({"pl": "250"})[0]) * 1.1)
        self.assertIn("mem_lock 0 -> 810", "\n".join(tu.summary()))

    def test_memory_algo_keeps_its_memory(self):
        sim = SimGpus("memory")
        tu = hs.AutoTuner({"pl": "400"}, 2, "perf", mem_locks=[9251, 5001, 810])
        self.assertEqual(sim.tune(tu, rounds=400), "done")
        self.assertNotIn("lock mem low", [n for n, _ in tu.stages])

    def test_supported_memory_clocks(self):
        text = "\n".join(["GPU 00000000:03:00.0", "    Supported Clocks",
                          "        Memory                                         : 9501 MHz",
                          "            Graphics                                   : 2100 MHz",
                          "            Graphics                                   : 210 MHz",
                          "        Memory                                         : 9251 MHz",
                          "            Graphics                                   : 2100 MHz",
                          "        Memory                                         : 810 MHz",
                          "            Graphics                                   : 2100 MHz",
                          "        Memory                                         : 405 MHz",
                          "            Graphics                                   : 420 MHz",
                          "GPU 00000000:04:00.0",
                          "        Memory                                         : 9501 MHz",
                          "            Graphics                                   : 2100 MHz",
                          "        Memory                                         : 810 MHz",
                          "            Graphics                                   : 2085 MHz"])
        gpus = hs.parse_supported_mem_clocks(text)
        self.assertEqual(gpus[0], {9501: 2100, 9251: 2100, 810: 2100, 405: 420})
        saved = hs.shutil.which, hs.subprocess.run
        hs.shutil.which = lambda name: "/usr/bin/nvidia-smi"
        hs.subprocess.run = lambda *a, **k: type("R", (), {"stdout": text})()
        try:
            self.assertEqual(hs.gpu_mem_locks(), [810])  # 9251 not on GPU1, 405 too slow for the core
        finally:
            hs.shutil.which, hs.subprocess.run = saved

    def test_gpu_live(self):
        out = "\n".join(["0, 0x03, 1860, 810, 299.12, 300.00, 52, 100, Not Active",
                         "1, 0x22, 1800, 810, 255.40, 300.00, 50, [N/A], Active"])
        saved = hs.shutil.which, hs.subprocess.run
        hs.shutil.which = lambda name: "/usr/bin/nvidia-smi"
        hs.subprocess.run = lambda *a, **k: type("R", (), {"stdout": out})()
        try:
            gpus = hs.gpu_live()
        finally:
            hs.shutil.which, hs.subprocess.run = saved
        self.assertEqual(gpus[0], {"gpu": 0, "bus": "03:00", "core": 1860, "mem": 810, "power": 299.12, "pl": 300,
                                   "temp": 52, "fan": 100, "power_capped": False})
        self.assertIsNone(gpus[1]["fan"])
        self.assertTrue(gpus[1]["power_capped"])
        text = "\n".join(hs.gpu_live_text(gpus))
        self.assertIn("GPU 0 (03:00): core 1860 MHz, mem 810 MHz, 299/300 W, 52 C, fan 100 %", text)
        self.assertIn("GPU 1 (22:00): core 1800 MHz, mem 810 MHz, 255/300 W (power limit reached), 50 C", text)
        self.assertEqual(hs.gpu_live_text([]), [])

    def test_hints_found(self):
        sim = SimGpus("memory", mem_max=11000)  # fails above +1500
        tu = hs.AutoTuner({"pl": "400"}, 2, "perf")
        self.assertEqual(sim.tune(tu, rounds=400), "done")
        fail = tu.hints_found()["mem_offset_fail"]
        self.assertTrue(all(v is not None and 1500 < v <= 1700 for v in fail), fail)

    def test_no_headroom_on_the_core(self):
        base = {"core_lock": "1875", "mem_lock": "810", "pl": "300"}
        sim = SimGpus("core", core_max=1880)  # +60 MHz in the probe fails
        tu = hs.AutoTuner(base, 2, "perf")
        self.assertEqual(sim.tune(tu), "done")
        self.assertIn("core", tu.profile["failed"])
        self.assertNotIn("raise core", [n for n, _ in tu.stages])
        self.assertEqual(hs.normalize_oc(tu.final_oc())["core_lock"], "1875")

    def test_unstable_start_aborts(self):
        sim = SimGpus("core", core_max=1800)
        tu = hs.AutoTuner({"core_lock": "1875", "pl": "400"}, 2, "perf")
        self.assertEqual(sim.tune(tu), "abort")
        self.assertIn("probe: the starting OC is not stable", tu.error)

    def test_validation_steps_back(self):
        v = hs.OcValidate({"mem_offset": "1000", "pl": "300"}, 2, [("mem_offset", 100, 1)])
        self.assertEqual(v.result([1e8, None], {1}, "GPU error"), "next")
        self.assertEqual(hs.normalize_oc(v.final_oc())["mem_offset"], "1000 900")
        self.assertEqual(v.result([1e8, 1e8]), "done")

    def test_daemon_uses_the_tuned_oc(self):
        d = hs.Daemon.__new__(hs.Daemon)
        d.state, d.oc_by_algo, d.cfg = {}, {}, {"flight_sheet": {"algo": "pearlhash"}}
        job = {"key": "ETC", "algo": "etchash"}
        self.assertEqual(d.oc_for(job), ("stock", {}))
        d.state["tuned_oc"] = {"etchash": {"oc": {"mem_offset": "2000"}, "goal": "perf"}}
        self.assertEqual(d.oc_for(job), ("tuned", {"mem_offset": "2000"}))
        d.oc_by_algo["etchash"] = {"mem_offset": "1500"}  # an oc line wins
        self.assertEqual(d.oc_for(job)[0], "etchash")

    def test_oc_per_miner(self):
        e = hs.parse_extra("oc pearlhash core=180 pl=300; oc pearlhash miner=forge core=150 pl=290")
        self.assertEqual(e["oc"], {"pearlhash": {"core_offset": "180", "pl": "300"},
                                   "pearlhash@forge": {"core_offset": "150", "pl": "290"}})
        for bad in ("oc pearlhash miner=nope pl=300", "oc kawpow miner=forge pl=300"):
            with self.assertRaises(hs.HiveSwitchError):
                hs.parse_extra(bad)
        d = hs.Daemon.__new__(hs.Daemon)
        d.state, d.cfg = {}, {"flight_sheet": {"algo": "pearlhash"}}
        d.oc_by_algo = {str(k): v for k, v in e["oc"].items()}
        forge, krig = {"key": "PRL", "algo": "pearlhash", "miner": "forge"}, {"key": "PRL", "algo": "pearlhash", "miner": "krig"}
        self.assertEqual(d.oc_for(forge), ("pearlhash@forge", {"core_offset": "150", "pl": "290"}))
        self.assertEqual(d.oc_for(krig), ("pearlhash", {"core_offset": "180", "pl": "300"}))
        # tuned OCs: per algo and miner; one saved before 1.1.15 (per algo) serves any miner
        d.oc_by_algo = {}
        d.state["tuned_oc"] = {"pearlhash": {"oc": {"pl": "280"}}, "pearlhash@forge": {"oc": {"pl": "270"}}}
        self.assertEqual(d.oc_for(forge), ("tuned", {"pl": "270"}))
        self.assertEqual(d.oc_for(krig), ("tuned", {"pl": "280"}))
        self.assertEqual(d.tuned_entry("pearlhash", "krig")[0], "pearlhash")
        # same "tuned" label, other values: applied again
        applied, saved = [], hs.apply_oc
        hs.apply_oc = lambda oc, label: applied.append(oc)
        try:
            d.oc_current = None
            d.set_oc(forge)
            d.set_oc(forge)
            d.set_oc(krig)
        finally:
            hs.apply_oc = saved
        self.assertEqual(applied, [{"pl": "270"}, {"pl": "280"}])
        # the line a tuning gives: miner= only for a miner that is not the one picked by default
        self.assertEqual(hs.oc_line("pearlhash", {"pl": "300"}, "forge"), "oc pearlhash miner=forge pl=300")
        self.assertEqual(hs.oc_line("pearlhash", {"pl": "300"}), "oc pearlhash pl=300")
        d.coins = {"PRL": {"algo": "pearlhash", "miner": "forge", "urls": ["stratum+ssl://prl-eu.kryptex.network:8048"]},
                   "XEL": {"algo": "xelishashv3", "miner": "srbminer", "urls": ["stratum+tcp://xel"]}}
        self.assertEqual(d.forced_miner("PRL"), "forge")
        d.coins["PRL"]["miner"] = "krig"
        self.assertIsNone(d.forced_miner("PRL"))

    def test_request_auto(self):
        d = hs.Daemon.__new__(hs.Daemon)
        d.coins = {"ETC": {"algo": "etchash"}}
        d.tune, d.tune_request = None, None
        self.assertIn("auto eco", d.request_tune("ETC", None, "auto", goal="eco"))
        self.assertEqual((d.tune_request["pl"], d.tune_request["goal"]), (None, "eco"))
        d.tune_request = None
        with self.assertRaises(hs.HiveSwitchError):
            d.request_tune("ETC", None, "auto", goal="fast")
        with self.assertRaises(hs.HiveSwitchError):
            d.request_tune("ETC", None, "core")  # a manual tuning still needs the power limit

    def autotune_daemon(self):
        d = hs.Daemon.__new__(hs.Daemon)
        d.coins = {"PRL": {"key": "PRL", "algo": "pearlhash"}, "ETC": {"key": "ETC", "algo": "etchash"},
                   "XEL": {"key": "XEL", "algo": "xelishashv3"}, "NEXA": {"key": "NEXA", "algo": "nexapow"}}
        d.state, d.state_path, d.oc_by_algo = {}, os.devnull, {"pearlhash": {"core_lock": "1875"}}
        d.cfg = {"flight_sheet": {"algo": "pearlhash"}}
        d.autotune, d.bench, d.tune, d.tune_request, d.force = "on", None, None, None, None
        d.power_cost = 0.0
        # PRL on top (has an oc line), XEL at 80 % of it, ETC at 75 %, NEXA at 10 %
        d.ranking = {"revs": {"PRL": 1.0, "XEL": 0.8, "ETC": 0.75, "NEXA": 0.1}}
        d.child = type("C", (), {"alive": lambda self: True, "coin": {"key": "PRL"}, "started": 0.0})()
        return d

    def test_autotune_picks_the_coins_near_the_top(self):
        d = self.autotune_daemon()
        saved = hs.has_nvidia, hs.save_json
        hs.has_nvidia, hs.save_json = (lambda: True), (lambda p, x: None)
        try:
            d.maybe_autotune(100.0)  # the coin mined started 100 s ago only
            self.assertIsNone(d.tune_request)
            d.maybe_autotune(d.AUTOTUNE_AFTER_SEC + 1)
            # not PRL (its oc line), XEL first (best), and the coin mined does not matter
            self.assertEqual((d.tune_request["key"], d.tune_request["what"], d.tune_request["goal"]),
                             ("XEL", "auto", "perf"))
            d.tune_request = None
            d.maybe_autotune(d.AUTOTUNE_AFTER_SEC + 2)
            self.assertEqual(d.tune_request["key"], "ETC")  # once per algo: XEL tried, ETC next
            d.tune_request = None
            d.maybe_autotune(d.AUTOTUNE_AFTER_SEC + 3)
            self.assertIsNone(d.tune_request)  # NEXA earns too little to be worth a tuning
        finally:
            hs.has_nvidia, hs.save_json = saved

    def test_autotune_goal_follows_the_electricity_price(self):
        d = self.autotune_daemon()
        self.assertEqual(d.tune_goal(), "perf")
        self.assertEqual(d.tune_goal("option"), "perf")
        d.power_cost = 0.2
        self.assertEqual(d.tune_goal(), "eco")
        d.autotune = "perf"  # forced by the option
        self.assertEqual(d.tune_goal("option"), "perf")
        self.assertEqual(d.tune_goal("eco"), "eco")
        self.assertIn("auto eco", d.request_tune("ETC", None, "auto"))

    def test_autotune_option(self):
        e = hs.parse_extra("kryptex wallet=krxABC coins=ERG\noption autotune=eco")
        self.assertEqual(e["switch"]["autotune"], "eco")
        e = hs.parse_extra("kryptex wallet=krxABC coins=ERG\noption autotune=on")
        self.assertEqual(e["switch"]["autotune"], "on")
        with self.assertRaises(hs.HiveSwitchError):
            hs.parse_extra("kryptex wallet=krxABC coins=ERG\noption autotune=fast")


class PoolShortcuts(unittest.TestCase):
    FS = {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krxABC/%WORKER_NAME%", "pass": "x",
          "algo": "pearlhash"}

    def setUp(self):
        self.saved = hs.has_nvidia
        hs.has_nvidia = lambda: True

    def tearDown(self):
        hs.has_nvidia = self.saved

    def coins(self, text):
        return hs.build_coins({"flight_sheet": self.FS, "meta_coin": "PRL", "extra": hs.parse_extra(text)}, "Rig2")

    def test_new_kryptex_coins(self):
        c = self.coins("kryptex wallet=0x00a1b2c3 coins=QUAI; kryptex wallet=krxABC coins=ERG,CFX,ETHW")
        self.assertEqual(c["QUAI"]["url"], "stratum+tcp://quai-kawpow-eu.kryptex.network:7043")
        self.assertEqual(c["QUAI"]["miner"], "rigel")
        self.assertIn("stratum+tcp://quai-kawpow.kryptex.network:7043", c["QUAI"]["urls"])
        self.assertIn("stratum+tcp://quai-kawpow-us.kryptex.network:7043", c["QUAI"]["urls"])
        self.assertIn("--coin", hs.rigel_args(dict(c["QUAI"], extra_args=[]), 1))
        self.assertEqual((c["ERG"]["algo"], c["CFX"]["algo"], c["ETHW"]["algo"]), ("autolykos2", "octopus", "ethash"))
        self.assertEqual(c["CFX"]["miner"], "rigel")
        self.assertEqual(c["ETHW"]["user"], "krxABC/Rig2")

    def test_coin_wallet(self):
        c = self.coins("kryptex wallet=krxOTHER coins=ERG; coin ERG core=100 mem=2000; kryptex wallet=krxB/w2 coins=ETC")
        self.assertEqual(c["ERG"]["user"], "krxOTHER/Rig2")
        self.assertEqual(c["ERG"]["oc"], {"core_offset": "100", "mem_offset": "2000"})
        self.assertEqual(c["ETC"]["user"], "krxB/w2")
        self.assertEqual(c["ETC"]["url"], "stratum+tcp://etc.kryptex.network:7033")

    def test_errors(self):
        self.assertEqual(hs.parse_extra("zpool wallet=RAddr pay=rvn")["zpool"], {"address": "RAddr", "currency": "RVN"})
        self.assertEqual(self.coins("kryptex wallet=krxB coins=ERG")["ERG"]["user"], "krxB/Rig2")
        for bad in ("kryptex wallet=krxB coins=FOO", "kryptex wallet=krxB coins=ERG extra", "zpool wallet=R",
                    "zpool wallet=R pay=RVN x=1", "pool coin=RV.N algo=kawpow url=stratum+tcp://h:1 wallet=W"):
            with self.assertRaises(hs.HiveSwitchError):
                hs.parse_extra(bad)


class BenchSettings(unittest.TestCase):
    KRX = "kryptex wallet=krx coins=PRL,ETC"

    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.saved = (hs.DATA_DIR, hs.Child, hs.ensure_miner, hs.hive_message, hs.gpu_signature, hs.time.time,
                      hs.has_nvidia)
        hs.DATA_DIR = self.tmp
        hs.Child = FakeChild
        hs.ensure_miner = lambda name: "/bin/true"
        hs.hive_message = lambda *a: None
        hs.gpu_signature = lambda: ""
        hs.time.time = lambda: FakeChild.now
        hs.has_nvidia = lambda: True
        FakeChild.instances, FakeChild.now = [], 1000.0

    def tearDown(self):
        (hs.DATA_DIR, hs.Child, hs.ensure_miner, hs.hive_message, hs.gpu_signature, hs.time.time,
         hs.has_nvidia) = self.saved

    def daemon(self, extra):
        import json
        cfg = os.path.join(self.tmp, "config.json")
        with open(cfg, "w") as f:
            json.dump({"flight_sheet": {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krx/w",
                                        "algo": "pearlhash"}, "extra": extra,
                       "meta": '{"custom": {"coin": "PRL"}}'}, f)
        return hs.Daemon(cfg, 0)

    def test_parse(self):
        for v in ("on", "yes", "1"):
            self.assertEqual(hs.parse_extra("option autobench=" + v)["switch"]["benchmark"], "on", v)
        for mode in ("new", "full", "off", "on"):
            self.assertEqual(hs.parse_extra("option autobench=" + mode)["switch"]["benchmark"], mode)
        with self.assertRaises(hs.HiveSwitchError):
            hs.parse_extra("option autobench=sometimes")

    def test_auto_new_by_default(self):
        self.assertEqual(self.daemon(self.KRX).autobench, "new")
        d = self.daemon(self.KRX + "; option autobench=off")
        self.assertEqual(d.autobench, "off")
        d.start("PRL", "test")
        FakeChild.now += d.BENCH_AFTER_SEC + 1
        d.maybe_bench(FakeChild.now)
        self.assertIsNone(d.bench)
        self.assertEqual(self.daemon(self.KRX + "; option autobench=on").autobench, "on")
        self.assertEqual(self.daemon(self.KRX + "; option autobench=full").autobench, "full")

    def test_bench_from_shell(self):
        d = self.daemon("kryptex wallet=krx coins=PRL,ETC,XEL")
        self.assertEqual(d.request_bench("etc"), ["ETC"])
        d.start("PRL", "test")
        d.maybe_bench(FakeChild.now)  # right after the start, no 10 min wait
        self.assertEqual(d.bench["key"], "ETC")
        d.end_bench(300e6, None)
        self.assertEqual(d.child.coin["key"], "PRL")


class ProfitDisplay(unittest.TestCase):
    RANK = {"t": 0, "btc_usd": 100000.0, "revs": {"PRL": 0.00013782, "RVN": 0.00000895, "ETC": 0.00000204},
            "hashrates": {"PRL": 503.1e12, "RVN": 181.2e6, "ETC": 369.3e6}, "skipped": ["QUAI", "ZP-KAWPOW"]}

    def test_lines(self):
        lines = hs.ranking_lines(self.RANK, current="PRL")
        self.assertEqual(lines[0], "#1 PRL 13.78$/day (0.00013782 BTC/day) Hash: 503.10 TH/s  <- mining")
        self.assertEqual(lines[1], "#2 RVN 0.895$/day (-94%) (0.00000895 BTC/day) Hash: 181.20 MH/s")
        self.assertTrue(lines[2].startswith("#3 ETC 0.204$/day (-99%)"))
        self.assertIn("QUAI, ZP-KAWPOW", lines[3])

    def test_lines_without_price(self):
        lines = hs.ranking_lines(dict(self.RANK, btc_usd=None))
        self.assertEqual(lines[1], "#2 RVN (-94%) (0.00000895 BTC/day) Hash: 181.20 MH/s")

    def test_btc_price_sources(self):
        saved = hs.http_get_json
        try:
            def first_down(url, timeout=20):
                if "coinbase" in url:
                    raise OSError("down")
                return {"bitcoin": {"usd": 95432.1}}
            hs.http_get_json = first_down
            self.assertEqual(hs.fetch_btc_usd(), 95432.1)
            hs.http_get_json = lambda url, timeout=20: {"data": {"base": "BTC", "currency": "USD",
                                                                 "amount": "95000.5"}}
            self.assertEqual(hs.fetch_btc_usd(), 95000.5)
            hs.http_get_json = lambda url, timeout=20: (_ for _ in ()).throw(OSError("x"))
            self.assertIsNone(hs.fetch_btc_usd())
        finally:
            hs.http_get_json = saved

    def test_top_label_and_text(self):
        d = hs.Daemon.__new__(hs.Daemon)
        d.coins = {"PRL": {}, "RVN": {}, "ETC": {}}
        d.child = None
        d.ranking = None
        d.state = {}
        self.assertEqual(d.top_label(), "")
        self.assertIn("no profitability check yet", d.profit_text())
        d.ranking = dict(self.RANK)
        self.assertEqual(d.top_label("PRL"), " 13.78$/d")
        self.assertEqual(d.top_label("XEL"), " (top PRL 13.78$/d)")
        # coin mined but not ranked (measured again after an OC change): no false top
        d.coins["QUANTUS"] = {}
        self.assertEqual(d.top_label("QUANTUS"), " measuring 0/30")
        d.state = {"measured": {"QUANTUS": {"n": 12}}}
        d.measure_ok = lambda m, key: True
        self.assertEqual(d.top_label("QUANTUS"), " measuring 12/30")  # samples of the 30 needed
        d.measure_ok = lambda m, key: False
        self.assertEqual(d.top_label("QUANTUS"), " measuring 0/30")   # taken with another OC or miner
        d.bench = {"key": "QUANTUS"}
        self.assertEqual(d.top_label("QUANTUS"), " (top PRL 13.78$/d)")
        d.bench = None
        d.ranking = dict(self.RANK, btc_usd=None)
        self.assertEqual(d.top_label("PRL"), "")
        self.assertEqual(d.top_label("XEL"), " (top PRL)")
        d.ranking = dict(self.RANK)
        text = d.profit_text()
        self.assertIn("BTC 100000$", text)
        self.assertIn("#2 RVN", text)
        self.assertIn("dev fee (1 %) not deducted", text)

    def test_fee_slot_line_shows_user_coin_label(self):
        d = hs.Daemon.__new__(hs.Daemon)
        d.coins = {"PRL": {}, "RVN": {}, "ETC": {}}
        d.ranking = dict(self.RANK)
        d.bench = None
        d.fee_user_key = "PRL"
        child = type("C", (), {"coin": {"key": "DEVFEE"}})()
        self.assertEqual(d.activity(child) + d.top_label(d.shown_key(child)), "PRL 13.78$/d")


class TopAnnounce(unittest.TestCase):
    def setUp(self):
        self.saved = hs.hive_message
        self.msgs = []
        hs.hive_message = lambda level, text: self.msgs.append(text)
        d = hs.Daemon.__new__(hs.Daemon)
        d.coins = {"PRL": {}, "RVN": {}, "ETC": {}}
        d.state = {}
        d.threshold = 5.0
        self.d = d

    def tearDown(self):
        hs.hive_message = self.saved

    def test_messages(self):
        d = self.d
        d.announce_top({"PRL": 1.0, "RVN": 0.5}, 10.0)
        self.assertEqual(self.msgs, [])  # first check: silent
        d.announce_top({"PRL": 1.0, "RVN": 1.03}, 10.0)
        self.assertEqual(self.msgs, [])  # leads by less than the threshold
        d.announce_top({"PRL": 1.0, "RVN": 1.2}, 10.0)
        self.assertEqual(self.msgs, ["hiveswitch: top coin RVN 12.00$/day (was PRL 10.00$/day)"])
        d.announce_top({"PRL": 1.0, "RVN": 1.2}, 10.0)
        self.assertEqual(len(self.msgs), 1)  # unchanged: no repeat
        d.announce_top({"ETC": 0.1, "PRL": 0.05}, None)
        self.assertEqual(len(self.msgs), 1)  # RVN not ranked this round (re-measured): no false alarm
        del d.coins["RVN"]  # RVN removed from the config
        d.announce_top({"ETC": 0.1, "PRL": 0.05}, None)
        self.assertEqual(self.msgs[-1], "hiveswitch: top coin ETC 0.10000000 BTC/day (was RVN)")

    def test_top_message_off(self):
        d = self.d
        d.notify = dict(hs.NOTIFY_DEFAULTS, top=False)
        d.announce_top({"PRL": 1.0, "RVN": 0.5}, 10.0)
        d.announce_top({"PRL": 1.0, "RVN": 1.2}, 10.0)
        self.assertEqual(self.msgs, [])
        self.assertEqual(d.state["top_announced"], "RVN")  # followed anyway: no stale message if turned on


class Units(unittest.TestCase):
    def test_money(self):
        u = hs.Units()
        self.assertEqual(u.money(0.00012359, 56910.0), "7.03$/day")
        self.assertEqual(u.money(0.00012359, 56910.0, short=True), "7.03$/d")
        self.assertEqual(u.money(0.00012359, None), "0.00012359 BTC/day")
        u = hs.Units("eur", "month")
        self.assertEqual(u.fiat, "eur")
        self.assertEqual(u.money(0.00012359, 50000.0), "185.38€/month")
        self.assertEqual(u.money(0.00012359, 50000.0, short=True), "185.38€/mo")
        self.assertEqual(hs.Units("€", "h").money(0.00012359, 50000.0), "0.257€/hour")
        self.assertEqual(hs.Units("chf").money(0.0002, 50000.0), "10.00 CHF/day")
        u = hs.Units("sat", "d")
        self.assertEqual(u.fiat, "usd")
        self.assertEqual(u.money(0.00012359, 56910.0, short=True), "12359 sat/d")
        self.assertEqual(hs.Units("btc", "w").money(0.0001, 56910.0), "0.00070000 BTC/week")
        for bad in (("xyz", "d"), ("usd", "year")):
            with self.assertRaises(hs.HiveSwitchError):
                hs.Units(*bad)

    def test_ranking_lines(self):
        rank = dict(ProfitDisplay.RANK, btc_usd=50000.0)
        lines = hs.ranking_lines(rank, "PRL", hs.Units("eur", "m"))
        self.assertEqual(lines[0], "#1 PRL 206.73€/month (0.00413460 BTC/month) Hash: 503.10 TH/s  <- mining")
        lines = hs.ranking_lines(rank, None, hs.Units("sat"))
        self.assertEqual(lines[1], "#2 RVN (-94%) (895 sat/day) Hash: 181.20 MH/s")

    def test_btc_price_in_eur(self):
        saved, urls = hs.http_get_json, []

        def fake(url, timeout=20):
            urls.append(url)
            if "coinbase" in url:
                raise OSError("down")
            return {"bitcoin": {"eur": 49000.0}}
        try:
            hs.http_get_json = fake
            self.assertEqual(hs.fetch_btc_usd("eur"), 49000.0)
        finally:
            hs.http_get_json = saved
        self.assertEqual(urls, ["https://api.coinbase.com/v2/prices/BTC-EUR/spot",
                                "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=eur"])

    def test_history_in_eur(self):
        hist = [{"t": 1e9, "btc": {"PRL": 0.0001}, "usd": 50000, "fiat": "eur"},
                {"t": 1e9 + 3600, "btc": {"PRL": 0.0001}, "usd": 60000}]  # price in USD: not shown in EUR
        lines = hs.profit_history_lines(hist, "PRL", units=hs.Units("eur"))
        self.assertIn("5.00€/day  0.00010000 BTC/day  (2 h)", "\n".join(lines))
        lines = hs.profit_history_lines(hist, "PRL")
        self.assertIn("6.00$/day  0.00010000 BTC/day  (2 h)", "\n".join(lines))


class NotifyOptions(unittest.TestCase):
    def setUp(self):
        self.saved = hs.hive_message
        self.msgs = []
        hs.hive_message = lambda level, text: self.msgs.append(text)
        d = hs.Daemon.__new__(hs.Daemon)
        d.coins = {"PRL": {}, "QUANTUS": {}, "RVN": {}}
        d.state = {}
        self.d = d

    def tearDown(self):
        hs.hive_message = self.saved

    def test_config(self):
        cfg = hs.parse_simple_config("option notify=off notify_top=on notify_close=5% notify_daily=8:30\n"
                                     "option unit=eur period=month")
        self.assertEqual(cfg["display"], {"unit": "eur", "period": "month"})
        n = hs.parse_notify(cfg["notify"])
        self.assertEqual(n, {"top": True, "switch": False, "new_coin": False, "bench": False,
                             "close": 5.0, "daily": (8, 30)})
        self.assertEqual(hs.parse_notify(None), hs.NOTIFY_DEFAULTS)
        self.assertEqual(hs.parse_notify({"daily": "21h", "close": "off", "new": "no"})["daily"], (21, 0))
        for bad in ("option notify_daily=25:00", "option notify_close=abc", "option notify_top=maybe",
                    "option unit=yen", "option period=year", "option notify=sometimes"):
            with self.assertRaises(hs.HiveSwitchError, msg=bad):
                hs.parse_simple_config(bad)

    def test_close(self):
        d = self.d
        d.notify = dict(hs.NOTIFY_DEFAULTS, close=5.0)
        d.announce_close(0, {"PRL": 1.0, "QUANTUS": 0.90}, 10.0, "PRL")
        self.assertEqual(self.msgs, [])  # 10 % behind
        d.announce_close(0, {"PRL": 1.0, "QUANTUS": 0.96}, 10.0, "PRL")
        self.assertEqual(self.msgs, ["hiveswitch: QUANTUS is 4.0 % behind PRL (9.60$/day vs 10.00$/day)"])
        d.announce_close(0, {"PRL": 1.0, "QUANTUS": 0.97}, 10.0, "PRL")
        d.announce_close(0, {"QUANTUS": 1.0, "PRL": 0.98}, 10.0, "PRL")  # swapped: same pair, no repeat
        d.announce_close(0, {"PRL": 1.0, "QUANTUS": 0.93}, 10.0, "PRL")  # 7 %: not far enough to re-arm
        d.announce_close(0, {"PRL": 1.0, "QUANTUS": 0.97}, 10.0, "PRL")
        self.assertEqual(len(self.msgs), 1)
        d.announce_close(0, {"PRL": 1.0, "QUANTUS": 0.85}, 10.0, "PRL")  # 15 % > 2 x 5 %: re-armed
        d.announce_close(0, {"PRL": 1.0, "QUANTUS": 0.97}, 10.0, "PRL")
        self.assertEqual(len(self.msgs), 2)
        d.state.pop("close_announced")
        d.announce_close(0, {"QUANTUS": 0.97}, 10.0, "PRL")  # PRL being measured again: no message
        d.announce_close(0, {"PRL": 1.0, "QUANTUS": 0.97}, 10.0, "PRL")
        self.assertEqual(len(self.msgs), 3)
        d.notify = dict(hs.NOTIFY_DEFAULTS)  # off by default
        d.state.pop("close_announced")
        d.announce_close(0, {"PRL": 1.0, "QUANTUS": 0.99}, 10.0, "PRL")
        self.assertEqual(len(self.msgs), 3)

    def test_daily(self):
        d = self.d
        d.notify = dict(hs.NOTIFY_DEFAULTS, daily=(8, 0))
        revs = {"PRL": 0.00012359, "QUANTUS": 0.000115, "RVN": 0.00001}
        day = time.mktime((2026, 12, 3, 0, 0, 0, 0, 0, -1))
        d.state["current"] = "PRL"
        d.state["profit_hist"] = [{"t": day + 8 * 3600 - h * 3600, "btc": {"PRL": 0.00012, "QUANTUS": 0.0001},
                                   "usd": 50000, "mining": "PRL"} for h in range(1, 25)]
        d.announce_daily(day + 7 * 3600 + 59 * 60, revs, 56910.0, "PRL")
        self.assertEqual(self.msgs, [])  # before 08:00
        d.announce_daily(day + 8 * 3600 + 120, revs, 56910.0, "PRL")
        self.assertEqual(self.msgs, ["hiveswitch daily: mining PRL 7.03$/day (last 24 h: 6.00$/day) | "
                                     "#1 PRL 7.03$/day, #2 QUANTUS 6.54$/day (-7%), #3 RVN 0.569$/day (-92%)"])
        d.announce_daily(day + 9 * 3600, revs, 56910.0, "PRL")
        self.assertEqual(len(self.msgs), 1)  # once a day
        d.announce_daily(day + 86400 + 12 * 3600, revs, 56910.0, "PRL")
        self.assertEqual(len(self.msgs), 1)  # started at 12:00, more than 3 h late: skipped that day
        d.announce_daily(day + 2 * 86400 + 8 * 3600 + 300, revs, None, None)
        self.assertEqual(self.msgs[-1], "hiveswitch daily: mining PRL 0.00012359 BTC/day | #1 PRL 0.00012359 "
                                        "BTC/day, #2 QUANTUS 0.00011500 BTC/day (-7%), #3 RVN 0.00001000 BTC/day (-92%)")

    def test_daily_waits_for_the_coin_measured(self):
        d = self.d
        d.notify = dict(hs.NOTIFY_DEFAULTS, daily=(8, 0))
        day = time.mktime((2026, 12, 3, 0, 0, 0, 0, 0, -1))
        revs = {"QUANTUS": 0.000115, "RVN": 0.00001}  # PRL mined, measured again after an OC change
        d.announce_daily(day + 8 * 3600 + 60, revs, 50000.0, "PRL")
        self.assertEqual(self.msgs, [])  # would show QUANTUS as #1 while mining PRL: wait
        d.announce_daily(day + 8 * 3600 + 35 * 60, dict(revs, PRL=0.00012359), 50000.0, "PRL")
        self.assertTrue(self.msgs[0].startswith("hiveswitch daily: mining PRL 6.18$/day | #1 PRL"))
        # still not measured near the end of the 3 h window: sent anyway, saying so
        d.state.pop("daily_sent")
        d.announce_daily(day + 10 * 3600 + 55 * 60, revs, 50000.0, "PRL")
        self.assertTrue(self.msgs[1].startswith("hiveswitch daily: mining PRL (measuring, not ranked) | #1 QUANTUS"))


class KryptexWorker(unittest.TestCase):
    def test_worker_added_on_kryptex_only(self):
        cfg = {"flight_sheet": {"url": "stratum+tcp://rvn.kryptex.network:7031", "user": "krxABC", "algo": "kawpow"},
               "meta_coin": "RVN", "extra": hs.parse_extra(
                   "kryptex wallet=krxABC coins=PRL,RVN\n"
                   "kryptex wallet=krxABC/other coins=ETC\n"
                   "pool coin=FIRO algo=firopow url=stratum+tcp://pool.woolypooly.com:3104 wallet=aFIROWALLET")}
        c = hs.build_coins(cfg, "Rig2")
        self.assertEqual(c["RVN"]["user"], "krxABC/Rig2")
        self.assertEqual(c["PRL"]["user"], "krxABC/Rig2")
        self.assertEqual(c["ETC"]["user"], "krxABC/other")  # worker given: kept
        self.assertEqual(c["FIRO"]["user"], "aFIROWALLET")  # other pool: untouched

    def test_quai_needs_a_wallet(self):
        fs = {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krxABC", "algo": "pearlhash"}
        for line in ("kryptex wallet=krxABC coins=PRL,RVN,QUAI",  # Kryptex account: "Invalid login" on QUAI
                     "kryptex wallet=krxABC coins=PRL,RVN; kryptex wallet=krxOTHER coins=QUAI"):
            cfg = {"flight_sheet": fs, "meta_coin": "PRL", "extra": hs.parse_extra(line)}
            with self.assertLogs(hs.log, "WARNING") as cm:
                c = hs.build_coins(cfg, "Rig2")
            self.assertEqual(sorted(c), ["PRL", "RVN"])
            self.assertIn("QUAI skipped, Kryptex pays QUAI only to your own wallet", cm.output[0])
            self.assertIn("kryptex wallet=YOUR_QUAI_ADDRESS coins=QUAI", cm.output[0])
        cfg = {"flight_sheet": fs, "meta_coin": "PRL", "extra": hs.parse_extra("kryptex wallet=0x00a1b2c3 coins=QUAI")}
        c = hs.build_coins(cfg, "Rig2")
        self.assertEqual(c["QUAI"]["user"], "0x00a1b2c3/Rig2")
        self.assertEqual(c["QUAI"]["url"], "stratum+tcp://quai-kawpow-eu.kryptex.network:7043")


class BenchFailuresPerPool(unittest.TestCase):
    def test_new_wallet_starts_again(self):
        d = hs.Daemon.__new__(hs.Daemon)
        d.coins = {"QUAI": {"url": "stratum+tcp://quai-kawpow-eu.kryptex.network:7043", "user": "krxABC/Rig2"}}
        d.state = {}
        self.assertEqual(d.bench_failed("QUAI", 100), 1)
        self.assertEqual(d.bench_failed("QUAI", 200), 2)
        self.assertEqual(d.bench_failures("QUAI"), (2, 200))
        d.coins["QUAI"]["user"] = "0x00a1b2c3/Rig2"  # wallet fixed: the refused logins do not count
        self.assertEqual(d.bench_failures("QUAI"), (0, 0))
        self.assertEqual(d.bench_failed("QUAI", 300), 1)
        d.state["bench_failed"]["OLD"] = 5  # older format, no pool: still counted
        d.coins["OLD"] = {}
        self.assertEqual(d.bench_failures("OLD"), (1, 5))


class CoreLockRule(unittest.TestCase):
    def test_core_500_and_more_is_a_lock(self):
        cmd = hs.oc_commands({"core_offset": "1100", "mem_offset": "1600", "pl": "280"}, 4)
        self.assertEqual(cmd, [["--setcoreoffset", "0", "--setcore", "1100", "--setmemoffset", "1600",
                                "--setmem", "0", "--setpl", "280"]])
        cmd = hs.oc_commands({"core_offset": "100"}, 1)[0]
        self.assertEqual(cmd[:4], ["--setcoreoffset", "100", "--setcore", "0"])
        # per GPU: only the cards with a value >= 500 are locked
        cmds = hs.oc_commands({"core_offset": "1100 150"}, 2)
        self.assertEqual(cmds[0][:6], ["-i", "0", "--setcoreoffset", "0", "--setcore", "1100"])
        self.assertEqual(cmds[1][:6], ["-i", "1", "--setcoreoffset", "150", "--setcore", "0"])


class OcSignature(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.saved = hs.NVIDIA_OC_CONF
        hs.NVIDIA_OC_CONF = os.path.join(self.tmp, "nvidia-oc.conf")
        with open(hs.NVIDIA_OC_CONF, "w") as f:
            f.write('CLOCK="180"\nLCLOCK="1875"\nMEM=""\nLMEM="810"\nPLIMIT="280"\n')
        d = hs.Daemon.__new__(hs.Daemon)
        d.cfg = {"flight_sheet": {"algo": "pearlhash"}}
        d.oc_by_algo = {"pearlhash": {"core_offset": "180", "core_lock": "1875", "mem_lock": "810", "pl": "280"},
                        "etchash": {"core_offset": "1100", "mem_offset": "1600", "pl": "280"}}
        d.coins = {"PRL": {"key": "PRL", "algo": "pearlhash"}, "ETC": {"key": "ETC", "algo": "etchash"}}
        self.d = d

    def tearDown(self):
        hs.NVIDIA_OC_CONF = self.saved

    def test_hive_measure_kept_when_values_equal(self):
        self.assertTrue(self.d.oc_matches("hive", "PRL"))  # same values as the flight sheet
        self.assertTrue(self.d.oc_matches(None, "PRL"))
        self.d.oc_by_algo["pearlhash"]["core_lock"] = "1850"
        self.assertFalse(self.d.oc_matches("hive", "PRL"))

    def test_old_raw_signature_still_matches(self):
        import json
        raw = json.dumps({"core_offset": "1100", "mem_offset": "1600", "pl": "280"}, sort_keys=True)
        self.assertTrue(self.d.oc_matches(raw, "ETC"))
        self.assertFalse(self.d.oc_matches("stock", "ETC"))

    def test_label_shows_lock(self):
        self.assertEqual(hs.oc_label({"core_offset": "1100", "mem_offset": "1600", "pl": "280"}),
                         "core_lock 1100, mem_offset 1600, pl 280")


class GpuErrors(unittest.TestCase):
    def test_xid_reported_once(self):
        saved = (hs.gpu_xids, hs.hive_message)
        msgs = []
        try:
            hs.hive_message = lambda level, text: msgs.append((level, text))
            d = hs.Daemon.__new__(hs.Daemon)
            d.xid_mark = 100.0
            hs.gpu_xids = lambda: [(50.0, "0000:01:00", 79)]  # old error, before the start
            d.check_gpu_errors("PRL")
            self.assertEqual(msgs, [])
            hs.gpu_xids = lambda: [(50.0, "0000:01:00", 79), (200.5, "0000:03:00", 109)]
            d.check_gpu_errors("PRL")
            self.assertEqual(msgs[0][0], "danger")
            self.assertIn("Xid 109 on 03:00", msgs[0][1])
            d.check_gpu_errors("PRL")
            self.assertEqual(len(msgs), 1)  # not repeated
        finally:
            hs.gpu_xids, hs.hive_message = saved

    def test_parse(self):
        line = "[123456.789012] NVRM: Xid (PCI:0000:03:00): 109, pid=1, name=krig-miner, CTX SWITCH TIMEOUT"
        self.assertEqual(hs.XID_RE.match(line).groups(), ("123456.789012", "0000:03:00", "109"))



class TuneDaemon(unittest.TestCase):
    """The daemon side of --tune with a fake miner: GPUs fail (Xid) above their ceiling."""
    CEIL = [1875, 1920]

    def setUp(self):
        self.saved = {n: getattr(hs, n) for n in ("gpu_xids", "gpu_readings", "apply_oc", "Child", "gpu_buses",
                                                   "ensure_miner", "hive_message", "save_json", "gpu_locks")}
        self.applied, self.xids, self.msgs, self.clock = {}, [], [], [1000.0]
        test = self

        class FakeChild(object):
            def __init__(self, coin, binary, port):
                self.coin, self.started = coin, test.clock[0]
                self.proc = type("P", (), {"returncode": None})()

            def alive(self):
                return True

            def stop(self, timeout=15):
                pass

            def stats(self):
                lock = [int(x) for x in hs.normalize_oc(test.applied)["core_lock"].split()]
                lock += [lock[-1]] * (2 - len(lock))
                hsr = [0 if lock[i] > test.CEIL[i] else lock[i] * 1e8 for i in range(2)]
                return sum(hsr) / 1e3, {"hs": [h / 1e3 for h in hsr], "hs_units": "khs", "bus_numbers": [3, 34],
                                        "ar": [10, 0]}

        def apply_oc(oc, label):
            test.applied = dict(oc)
            lock = [int(x) for x in hs.normalize_oc(oc)["core_lock"].split()]
            lock += [lock[-1]] * (2 - len(lock))
            for i in range(2):
                if lock[i] > test.CEIL[i]:
                    test.xids.append((test.clock[0], "0000:%02x:00" % [3, 34][i], 109))
            return True

        hs.gpu_xids = lambda: list(self.xids)
        hs.gpu_readings = lambda: [(270.0, 55, 1870), (265.0, 52, 1880)]
        hs.apply_oc, hs.Child, hs.gpu_buses = apply_oc, FakeChild, lambda: [3, 34]
        hs.ensure_miner = lambda name: "/bin/krig"
        hs.hive_message = lambda level, text: self.msgs.append(text)
        hs.save_json = lambda path, data: None
        self.lost = []  # GPUs whose lock is lost once (read back as 1890)

        def gpu_locks():
            lock = [int(x) for x in hs.normalize_oc(test.applied)["core_lock"].split()]
            lock += [lock[-1]] * (2 - len(lock))
            out = [(1890 if i in test.lost else lock[i], 810) for i in range(2)]
            return out

        def apply_oc_relock(oc, label):
            test.lost = []
            return apply_oc(oc, label)

        hs.gpu_locks = gpu_locks
        hs.apply_oc = apply_oc_relock
        d = hs.Daemon.__new__(hs.Daemon)
        d.coins = {"PRL": {"key": "PRL", "algo": "pearlhash", "urls": ["stratum+ssl://prl-eu.kryptex.network:8048"], "miner": "krig"}}
        d.cfg = {"flight_sheet": {"algo": "pearlhash"}}
        d.oc_by_algo = {"pearlhash": {"core_offset": "180", "core_lock": "1875", "mem_lock": "810", "pl": "280"}}
        d.state, d.state_path, d.url_idx, d.api_port = {}, "x", {}, 40210
        d.tune, d.tune_request, d.child, d.oc_current, d.xid_mark = None, None, None, None, 0
        d.lock = __import__("threading").Lock()
        d.starts = []
        d.start = lambda key, reason, record=True: d.starts.append(key)
        self.d = d

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(hs, n, v)

    def test_full_run(self):
        d = self.d
        d.request_tune("PRL", "280", step="15", minutes="3", validate="30")
        d.begin_tune(self.clock[0])
        for _ in range(3000):
            if not d.tune:
                break
            self.clock[0] += 5
            d.tick_tune(self.clock[0])
        self.assertIsNone(d.tune)
        res = d.state["tune"]
        self.assertEqual(res.get("error"), None)
        self.assertEqual(res["final"], [1860, 1905])
        self.assertEqual(res["line"], "oc pearlhash core=180 core_lock=1860,1905 mem_lock=810 pl=280")
        self.assertEqual(d.starts, ["PRL"])
        self.assertTrue(any("Put in Extra config" in m for m in self.msgs))
        self.assertEqual(hs.normalize_oc(self.applied)["pl"], "280")
        phases = [st["phase"] for st in res["steps"]]
        self.assertEqual(phases[0], "base")
        self.assertEqual(phases[-1], "validate")
        self.assertTrue(any(st["event"] == "GPU error" for st in res["steps"]))
        text = hs.tune_report(res)
        self.assertIn("Status: done", text)
        self.assertIn("270 W  55 C", text)
        self.assertIn("not measured", text)  # other GPU when a round is cut short by a GPU error

    def test_auto_run_saves_the_tuned_oc(self):
        d, test = self.d, self
        d.coins["ETC"] = {"key": "ETC", "algo": "etchash", "urls": ["stratum+tcp://etc"], "miner": "srbminer"}
        Base = hs.Child

        class MemChild(Base):  # memory algo: the hashrate follows the memory offset, up to +1200
            def stats(self):
                off = int(hs.normalize_oc(test.applied)["mem_offset"].split()[0])
                hsr = [(9500 + min(off, 1200)) * 1e4] * 2 if off <= 1300 else [0, 0]
                return sum(hsr) / 1e3, {"hs": [h / 1e3 for h in hsr], "hs_units": "khs", "bus_numbers": [3, 34],
                                        "ar": [10, 0]}
        saved = hs.gpu_default_pl, hs.gpu_extra_readings, hs.gpu_locks
        hs.Child, hs.gpu_default_pl = MemChild, lambda: [320, 320]
        hs.gpu_extra_readings = lambda: [(False, 60, 9501), (False, 61, 9501)]
        hs.gpu_locks = lambda: []
        try:
            d.request_tune("ETC", None, "auto", minutes="3", validate="5")
            d.begin_tune(self.clock[0])
            self.assertEqual(hs.normalize_oc(self.applied)["pl"], "320")  # no pl in the OC: the GPU default
            for _ in range(5000):
                if not d.tune:
                    break
                self.clock[0] += 5
                d.tick_tune(self.clock[0])
        finally:
            hs.gpu_default_pl, hs.gpu_extra_readings, hs.gpu_locks = saved
        res = d.state["tune"]
        self.assertIsNone(res.get("error"))
        self.assertEqual(res["profile"]["kind"], "memory")
        tuned = d.state["tuned_oc"]["etchash@srbminer"]["oc"]
        # 200 MHz steps up to 1200, 1400 fails: 100 MHz steps from 1200, 1300 brings nothing
        self.assertEqual(tuned["mem_offset"], "1200")
        self.assertEqual(d.oc_for(d.coins["ETC"])[0], "tuned")
        m = d.state["measured"]["ETC"]  # the validation's measure feeds the profit ranking at once
        self.assertEqual((m["hs"], m["oc"]), ((9500 + 1200) * 1e4 * 2, d.oc_sig("ETC")))
        self.assertEqual(d.hashrate("ETC"), m["hs"])
        self.assertEqual(d.state["card_hints"]["mem_offset_fail"], [1400, 1400])
        self.assertEqual(d.state["tuned_oc"]["etchash@srbminer"]["steps"], [["mem_offset", 100, 1]])
        # steady hashrate: steps end after 60 s of measure instead of 3 min; the validation runs whole
        self.assertTrue(all(st.get("early") for st in res["steps"] if st["phase"] not in ("validate",) and not st["event"]))
        self.assertFalse(any(st.get("early") for st in res["steps"] if st["phase"] == "validate"))
        self.assertTrue(any("used from now on for etchash" in m for m in self.msgs))
        text = hs.tune_report(res)
        self.assertIn("Automatic tuning (perf): the algo needs the memory clock", text)
        self.assertIn("raise mem:", text)

    def test_gpu_error_with_a_tuned_oc_steps_back(self):
        d = self.d
        d.coins["ETC"] = {"key": "ETC", "algo": "etchash", "urls": ["stratum+tcp://etc"], "miner": "srbminer"}
        d.state["tuned_oc"] = {"etchash": {"oc": {"core_lock": "1100", "mem_offset": "2200 2200", "pl": "280"},
                                           "steps": [["mem_offset", 100, 1], ["core_lock", 15, -1]]}}
        d.state["measured"] = {"ETC": {"hs": 4e8, "n": 30, "oc": d.oc_sig("ETC"), "miner": "srbminer"}}
        d.child = type("C", (), {"alive": lambda self: True, "coin": d.coins["ETC"]})()
        d.oc_current, d.bench = "tuned", None
        d.check_tuned_errors()
        self.assertEqual(d.starts, [])  # no GPU error: nothing
        for n in range(1, 5):
            self.xids.append((float(n), "0000:22:00", 79))  # GPU1 (bus 34)
            d.oc_current = "tuned"
            d.check_tuned_errors()
            entry = d.state.get("tuned_oc", {}).get("etchash")
            if n <= d.TUNE_HEAL_MAX:  # the last raise (memory) one step back, on GPU1 only
                self.assertEqual(entry["oc"]["mem_offset"], "2200 %d" % (2200 - 100 * n))
                last = entry["healed"][-1]
                self.assertEqual((last["field"], last["gpus"], last["by"]), ("mem_offset", [1], -100))
                self.assertEqual(d.hashrate("ETC"), 4e8)  # measure kept for the new OC
        self.assertIsNone(entry)  # the 4th error: tuned OC dropped
        self.assertEqual(d.state["tuned_dropped"]["etchash"]["what"], "Xid 79 on 22:00 (GPU1)")
        self.assertIn("tuned OC dropped", d.oc_text())
        self.assertEqual(len(d.starts), 4)
        self.assertTrue(any("tuned OC dropped" in m for m in self.msgs))

    def test_tune_from_stock_clocks(self):
        d = self.d
        saved = hs.gpu_default_pl
        hs.gpu_default_pl = lambda: [320, 320]
        try:
            self.assertIn("from stock clocks", d.request_tune("PRL", None, "auto", start="stock"))
            d.begin_tune(self.clock[0])
        finally:
            hs.gpu_default_pl = saved
        oc = hs.normalize_oc(self.applied)  # the pearlhash oc line is not the start
        self.assertEqual((oc["core_lock"], oc["core_offset"], oc["mem_lock"], oc["pl"]), ("0", "0", "0", "320"))
        with self.assertRaises(hs.HiveSwitchError):
            d.request_tune("PRL", None, "auto", start="zero")

    def test_fatal_xid_ends_the_tune(self):
        d = self.d
        d.request_tune("PRL", "280", step="15", minutes="3", validate="30")
        d.begin_tune(self.clock[0])
        for _ in range(500):  # up to the climb
            self.clock[0] += 5
            d.tick_tune(self.clock[0])
            if d.tune["tuner"].phase == "climb" and d.tune["steps"]:
                break
        cur = list(d.tune["tuner"].cur)
        self.xids.append((self.clock[0], "0000:22:00", 154))  # rig2: GPU Reset Required (GPU1, bus 34)
        d.tick_tune(self.clock[0] + 5)
        self.assertIsNone(d.tune)
        res = d.state["tune"]
        self.assertIn("Xid 154", res["error"])
        self.assertIn("reboot", res["error"])
        self.assertEqual(res["steps"][-1]["event"], "GPU error (fatal)")
        self.assertEqual(d.starts, ["PRL"])
        # the value that hung GPU1 is kept for the next tunings on this rig
        self.assertEqual(d.state["card_hints"]["core_lock_fatal"], [None, cur[1]])

    def test_value_that_hung_a_gpu_is_never_tried_again(self):
        tu = hs.AutoTuner({"core_offset": "240", "pl": "280"}, 2,
                          hints={"core_offset_fatal": [None, 300], "core_offset_fail": [255, None]})
        st = tu.make_stage("raise core", tu.stage.oc())
        self.assertEqual(st.field, "core_offset")
        self.assertEqual(st.ceiling, [None, 300])
        self.assertEqual(st.near, [255, 300])
        st.good, st.phase = [240, 240], "climb"
        st._up()
        self.assertEqual(st.cur, [255, 255])  # near a known failure: fine steps (15)
        st.good = list(st.cur)
        st._up()
        st.good = list(st.cur)
        st._up()
        self.assertEqual(st.cur[1], 270)  # 2 fine steps below the value that hung it
        st.good = list(st.cur)
        st._up()
        self.assertEqual(st.state[1], "max")
        self.assertIn("hung the GPU at 300", st.why[1])
        self.assertEqual(st.cur[0], 300)  # GPU0 never hung: it climbs on

    def test_running_tune_is_saved_and_marked_interrupted(self):
        d = self.d
        d.request_tune("PRL", "280", step="15", minutes="3", validate="30")
        d.begin_tune(self.clock[0])
        for _ in range(200):  # a few steps
            self.clock[0] += 5
            d.tick_tune(self.clock[0])
            if len(d.tune["steps"]) >= 2:
                break
        saved = d.state["tune"]
        self.assertTrue(saved["running"])
        self.assertEqual(len(saved["steps"]), 2)
        self.assertIn("last", saved)
        self.assertNotIn("final", saved)
        # hiveswitch restarts (crash): the saved tune is marked interrupted, the report reads it
        state = json.loads(json.dumps(d.state))
        self.assertTrue(hs.mark_interrupted_tune(state))
        self.assertNotIn("running", state["tune"])
        self.assertIn("interrupted", state["tune"]["error"])
        self.assertTrue(any("interrupted" in m for m in self.msgs))
        self.assertFalse(hs.mark_interrupted_tune(state))  # only once
        self.assertIn("interrupted", hs.tune_report(state["tune"]))

    def test_steady_hashrate(self):
        d = self.d
        n = d.TUNE_STEADY_SEC // d.TICK_SEC
        r = {"samples": [[100.0] * n, [200.0] * n]}
        self.assertTrue(d.tune_steady(r))
        r["samples"][1] = [200.0] * (n // 2) + [201.0] * (n // 2)  # +0.5 %: still moving
        self.assertFalse(d.tune_steady(r))
        r["samples"][1] = [200.0] * (n - 1)  # not measured long enough
        self.assertFalse(d.tune_steady(r))

    def test_gpu_shares_from_the_miners(self):
        # answers of rig2 (2026-12-04), shortened
        krig = {"devices": [
            {"index": 0, "pci_address": "03:00.0", "algorithms": [{"name": "pearlhash", "shares": {"accepted": 35, "stale": 0, "rejected": 0}}]},
            {"index": 2, "pci_address": "22:00.0", "algorithms": [{"name": "pearlhash", "shares": {"accepted": 44, "stale": 1, "rejected": 2}}]}]}
        self.assertEqual(hs.gpu_shares("krig", krig), {"bus": [3, 34], "acc": [35, 44], "rej": [0, 2], "err": None})
        srb = {"gpu_devices": [{"id": 0, "bus_id": 3}, {"id": 2, "bus_id": 34}],
               "algorithms": [{"name": "phihash", "gpu_accepted_shares": {"gpu0": 4, "gpu2": 3},
                               "gpu_rejected_shares": {"gpu0": 0, "gpu2": 1}, "gpu_compute_errors": {"gpu0": 0, "gpu2": 5}}]}
        self.assertEqual(hs.gpu_shares("srbminer", srb), {"bus": [3, 34], "acc": [4, 3], "rej": [0, 1], "err": [0, 5]})
        rigel = {"algorithm": "sha512256d", "devices": [
            {"id": 0, "selected": True, "pci_address": "03:0", "solution_stat": {"sha512256d": {"accepted": 7, "rejected": 0, "invalid": 1}}},
            {"id": 1, "selected": True, "pci_address": "22:0", "solution_stat": {"sha512256d": {"accepted": 13, "rejected": 0, "invalid": 0}}}]}
        self.assertEqual(hs.gpu_shares("rigel", rigel), {"bus": [3, 34], "acc": [7, 13], "rej": [0, 0], "err": [1, 0]})
        self.assertIsNone(hs.gpu_shares("lolminer", {}))
        self.assertIsNone(hs.gpu_shares("krig", {"devices": [{"pci_address": "x"}]}))

    def test_bad_shares_fail_one_gpu(self):
        d = self.d
        d.request_tune("PRL", "280")
        d.begin_tune(self.clock[0])
        counters = {"bus": [3, 34], "acc": [10, 10], "rej": [0, 0], "err": [0, 0]}
        d.child.gpu_shares = lambda: {k: list(v) for k, v in counters.items()}
        r = d.tune["round"]
        self.assertEqual(d.tune_bad_shares(r, True), (set(), None))  # settling: starting counters
        counters["err"] = [0, 1]  # GPU1 computed a share wrong
        self.assertEqual(d.tune_bad_shares(r, False), ({1}, "invalid shares"))
        counters["err"] = [0, 0]
        counters["rej"], counters["acc"] = [3, 2], [12, 20]  # GPU0: 3 rejected of 5
        self.assertEqual(d.tune_bad_shares(r, False), ({0}, "rejected shares"))
        counters["rej"], counters["acc"] = [3, 0], [400, 400]  # 3 stale of 393: under 2 %
        self.assertEqual(d.tune_bad_shares(r, False), (set(), None))
        d.child.gpu_shares = lambda: None  # lolMiner, ForgeMiner: the rig's counters only
        r2 = {}
        d.tune_bad_shares(r2, True)
        self.assertIsNone(r2["gpu_shares"])

    def test_lost_lock_is_set_again(self):
        d = self.d
        d.request_tune("PRL", "280")
        d.begin_tune(self.clock[0])
        self.lost = [1]
        with self.assertLogs(hs.log, "WARNING") as cm:
            locks = d.tune_check_locks("test")
        self.assertIn("GPU1 1890", cm.output[0])
        self.assertEqual(locks, [1875, 1875])
        self.assertEqual(d.tune["round"]["relocked"], [1])
        d.tune["round"]["samples"] = [[1.8e11], [1.8e11]]
        d.tune_round_done(self.clock[0], set(), None, restart=False)
        st = d.tune["steps"][-1]
        self.assertEqual(st["relocked"], [1])
        self.assertIn("lock lost, set again", hs.tune_report(dict(d.tune_record(), steps=[st])))

    def test_lock_parse(self):
        saved = hs.subprocess.run, hs.shutil.which
        out = "HiveOS NVtool 1.8.8\n0;1875;810;\n1;1860;810;\n2;;810;\n"
        hs.shutil.which = lambda n: "/bin/nvtool"
        hs.subprocess.run = lambda *a, **k: type("R", (), {"stdout": out})()
        try:
            self.assertEqual(self.saved["gpu_locks"](), [(1875, 810), (1860, 810), (None, 810)])
        finally:
            hs.subprocess.run, hs.shutil.which = saved

    def test_stop(self):
        d = self.d
        d.request_tune("PRL", "280")
        d.begin_tune(self.clock[0])
        self.assertIn("stopping", d.stop_tune())
        d.tick_tune(self.clock[0] + 5)
        self.assertIsNone(d.tune)
        res = d.state["tune"]
        self.assertEqual(res["error"], "stopped")
        self.assertIsNone(d.oc_current)  # config OC applied again at the restart
        self.assertNotIn("final", res)
        self.assertEqual(res["last"], [1875, 1875])
        self.assertIn("last tried 1875", res["summary"][0])
        text = hs.tune_report(res)
        self.assertIn("start  last", text)
        self.assertIn("no OC to keep", text)

    def test_failed_report_shows_last_tried(self):
        # old record (before "last"): the column still shows something
        old = {"coin": "PRL", "start": [1875], "final": [1845], "error": "x", "buses": [3]}
        self.assertIn("1845", hs.tune_report(old))
        new = dict(old, last=[1860])
        del new["final"]
        self.assertIn("1875   1860", hs.tune_report(new))


class ProfitHistory(unittest.TestCase):
    def daemon(self):
        d = hs.Daemon.__new__(hs.Daemon)
        d.state, d.child, d.coins, d.ranking = {}, None, {"PRL": {}, "XEL": {}}, None
        d.hashrate = lambda k: 5.05e14
        return d

    def test_one_point_per_hour_kept_7_days(self):
        d = self.daemon()
        t0 = 1796000000 // 3600 * 3600
        for h in range(9 * 24):
            for m in (0, 30):  # two checks per hour: only the first is kept
                d.record_profit(t0 + h * 3600 + m * 60, {"PRL": 1.3e-4 + h * 1e-8, "XEL": 2e-5}, 60000.0, "PRL")
        hist = d.state["profit_hist"]
        self.assertEqual(len(hist), 7 * 24 + 1)
        self.assertEqual(hist[-1]["btc"]["PRL"], round(1.3e-4 + (9 * 24 - 1) * 1e-8, 10))
        self.assertEqual(hist[-1]["mining"], "PRL")
        self.assertEqual(hist[-1]["usd"], 60000)
        self.assertEqual(hist[-1]["hs"], 505000000000000)
        d.state["current"] = "PRL"  # startup check, miner not running yet
        d.record_profit(t0 + 9 * 24 * 3600, {"PRL": 1.3e-4}, 60000.0, None)
        self.assertEqual(d.state["profit_hist"][-1]["mining"], "PRL")

    def test_history_text(self):
        d = self.daemon()
        t0 = 1796000000 // 86400 * 86400 + 12 * 3600
        d.record_profit(t0 - 86400, {"PRL": 1.4e-4, "XEL": 2e-5}, 60000.0, "PRL")
        d.record_profit(t0, {"PRL": 1.3e-4, "XEL": 2e-5}, 60000.0, "XEL")
        text = d.history_text("prl")
        self.assertIn("PRL profitability, day averages", text)
        self.assertIn("8.40$/day", text)
        self.assertIn("-7.1 % vs day before", text)
        self.assertIn("Every hour, last 48 h:", text)
        self.assertIn("(mining XEL)", text)
        self.assertIn("No history for ETC", d.history_text("ETC"))
        d.ranking = {"t": t0, "revs": {"PRL": 1.3e-4, "XEL": 2e-5}, "btc_usd": 60000.0, "hashrates": {}}
        prof = d.profit_text()
        self.assertIn("PRL profitability, day averages", prof)
        self.assertIn("--history PRL", prof)
        self.assertNotIn("Every hour, last 48 h", prof)


class NewCoins(unittest.TestCase):
    WTM = {"Pearl": {"tag": "PRL", "algorithm": "Pearl", "btc_revenue": "0.00005246"},
           "Quantus": {"tag": "QUANTUS", "algorithm": "QPoW", "btc_revenue": "0.00002686"},
           "EPIC-ProgPow": {"tag": "EPIC", "algorithm": "ProgPow", "btc_revenue": "0.0000222", "lagging": True},
           "Aeternity": {"tag": "AE", "algorithm": "CuckooCycle", "btc_revenue": "0.00001"},
           "Ravencoin": {"tag": "RVN", "algorithm": "KawPow", "btc_revenue": "0.000009"},
           "Tiny": {"tag": "TINY", "algorithm": "KawPow", "btc_revenue": "0.0000000001"}}

    def setUp(self):
        self.saved = hs.hive_message, hs.has_nvidia
        self.msgs = []
        hs.hive_message = lambda level, text: self.msgs.append(text)
        hs.has_nvidia = lambda: True
        d = hs.Daemon.__new__(hs.Daemon)
        d.state, d.child, d.ranking = {"measured": {}}, None, None
        d.coins = {"PRL": {"algo": "pearlhash", "hashrate_hs": None}, "RVN": {"algo": "kawpow", "hashrate_hs": None}}
        d.wtm, d.wtm_configured = dict(self.WTM), {"Pearl"}  # RVN: no hashrate yet, still configured
        d.NEW_COIN_TOP = 5
        self.d = d

    def tearDown(self):
        hs.hive_message, hs.has_nvidia = self.saved

    def test_top_unknown(self):
        rows = self.d.new_coins()  # no hashrate measured yet: WhatToMine's own ranking
        self.assertEqual([(r["kind"], r["rank"], r["name"], r["algo"]) for r in rows],
                         [("wtm", 2, "Quantus", "quantus"), ("wtm", 3, "EPIC-ProgPow", "progpow_epic"),
                          ("wtm", 4, "Aeternity", None)])
        self.assertEqual(self.d.new_coin_line(rows[1]), "#3 EPIC (progpow_epic with srbminer), data lagging")
        self.assertEqual(self.d.new_coin_line(rows[2]), "#4 AE (no supported miner)")

    def test_announced_once_then_after_30_days(self):
        d, now = self.d, 1796000000.0
        d.announce_new_coins(now)
        self.assertEqual(len(self.msgs), 1)
        self.assertIn("in WhatToMine's top 5, algo not measured on your rig: #2 QUANTUS (quantus with srbminer)",
                      self.msgs[0])
        self.assertNotIn("AE", self.msgs[0])  # no miner for it: not announced
        d.announce_new_coins(now + 3600)
        self.assertEqual(len(self.msgs), 1)
        d.announce_new_coins(now + d.NEW_COIN_REMIND_SEC)
        self.assertEqual(len(self.msgs), 2)

    def test_profit_text_lists_them(self):
        d = self.d
        d.ranking = {"t": 0, "revs": {"PRL": 1e-4}, "btc_usd": 60000.0, "hashrates": {}}
        text = d.profit_text()
        self.assertIn("WhatToMine top 5 (its reference rig), not in your config, algo not measured on your rig:", text)
        self.assertIn("#2 QUANTUS", text)

    def test_ranked_with_your_hashrate(self):
        d = self.d
        d.coins["RVN"]["hashrate_hs"] = 181e6  # KawPow known on this rig
        kaw = {"algorithm": "KawPow", "nethash": 1e12, "block_time": 60}
        d.wtm.update({
            # WhatToMine's #1 (reference rig) but tiny on yours: not announced
            "Neox": dict(kaw, tag="NEOX", btc_revenue="0.0001", block_reward=1, exchange_rate=1e-9),
            # far down WhatToMine's list but #2 on your rig
            "Clore": dict(kaw, tag="CLORE", btc_revenue="0.000001", block_reward=1000, exchange_rate=1e-7),
            # NiceHash marketplace price, not a coin (seen on rig2: estimated at 498 $/day)
            "Nicehash-KawPow": dict(kaw, tag="NICEHASH", btc_revenue="0.01", nethash=1, block_reward=1,
                                    exchange_rate=1e-9, difficulty=1)})
        d.ranking = {"t": 0, "revs": {"PRL": 1.2e-4, "RVN": 8.7e-6}, "btc_usd": 50000.0, "hashrates": {}}
        d.NEW_COIN_TOP = 2
        rows = d.new_coins()
        self.assertEqual([(r["kind"], r["rank"], r["name"]) for r in rows], [("rig", 2, "Clore")])
        btc = 181e6 / 1e12 * 86400 / 60 * 1000 * 0.99 * 1e-7  # 1 % pool fee assumed
        self.assertAlmostEqual(rows[0]["btc"], btc)
        self.assertEqual(d.new_coin_line(rows[0]), "#2 CLORE ~1.29$/day (kawpow, your RVN hashrate)")
        d.announce_new_coins(1796000000.0)
        self.assertEqual(self.msgs, ["hiveswitch: not in your config, would be in the top 2 of your coins "
                                     "(estimate with your hashrate): #2 CLORE ~1.29$/day (kawpow, your RVN hashrate)"])
        text = d.profit_text()
        self.assertIn("Not in your config, would be in the top 2 of your coins", text)
        self.assertNotIn("NEOX", text)
        self.assertNotIn("NICEHASH", text)
        d.state["new_coins_announced"]["Nicehash-Ethash"] = 1  # announced by the test build: forgotten
        d.announce_new_coins(1796000000.0)
        self.assertNotIn("Nicehash-Ethash", d.state["new_coins_announced"])
        # a coin of the config skipped for its wallet (QUAI on Kryptex) says so
        d.cfg = {"extra": {"coins": {"CLORE": {}}}}
        saved = dict(hs.KRYPTEX_WALLET_ONLY)
        try:
            hs.KRYPTEX_WALLET_ONLY["CLORE"] = "a CLORE wallet"
            self.assertIn("in your config but skipped: needs your CLORE wallet", d.new_coin_line(rows[0]))
        finally:
            hs.KRYPTEX_WALLET_ONLY.clear()
            hs.KRYPTEX_WALLET_ONLY.update(saved)


class NetProfit(unittest.TestCase):
    def test_shares_window(self):
        m = {}
        hs.add_shares(m, 20, 1)
        self.assertEqual(hs.reject_ratio(m), 0.0)  # under 30 shares: not used yet
        hs.add_shares(m, 75, 4)
        self.assertAlmostEqual(hs.reject_ratio(m), 0.05)
        hs.add_shares(m, 5000, 0)  # window: old shares scaled down, recent ones weigh more
        self.assertAlmostEqual(m["acc"] + m["rej"], hs.REJECT_WINDOW, places=1)
        self.assertLess(hs.reject_ratio(m), 0.005)
        self.assertEqual(hs.reject_ratio(None), 0.0)

    def test_power_cost(self):
        # 1000 W, 24 h, 0.15 $/kWh = 3.60 $/day; at 60000 $/BTC
        self.assertAlmostEqual(hs.power_cost_btc(1000, 0.15, 60000.0), 3.6 / 60000.0)

    def test_decide_negative_profit(self):
        st = {}
        t, why = hs.decide("A", {"A": -1e-5, "B": -0.98e-5}, st, 0, 5, 30, 60)
        self.assertIsNone(t)  # +2 %, under the 5 % threshold
        self.assertIn("+2.0%", why)
        t, why = hs.decide("A", {"A": -1e-5, "B": 1e-5}, st, 0, 5, 30, 60)
        self.assertIn("+200.0%", why)

    def test_config(self):
        self.assertEqual(hs.parse_simple_config("option power_cost=0.15")["switch"], {"power_cost": "0.15"})
        self.assertEqual(hs.parse_simple_config("option power_cost=0,18")["switch"], {"power_cost": "0,18"})

    def daemon(self, cost=0.15):
        d = hs.Daemon.__new__(hs.Daemon)
        d.state = {"measured": {"PRL": {"hs": 5e14, "n": 30, "acc": 95, "rej": 5, "w": 1000.0},
                                "RVN": {"hs": 1.8e8}}}
        d.power_cost, d.child, d.share_mark = cost, None, None
        d.oc_matches = lambda stored, key: True
        d.btc_price = lambda: 60000.0
        return d

    def test_net_revenues(self):
        d = self.daemon()
        out = d.net_revenues({"PRL": 2e-4, "RVN": 1e-4})
        cost = 3.6 / 60000.0
        self.assertAlmostEqual(out["PRL"], 2e-4 * 0.95 - cost)
        self.assertAlmostEqual(out["RVN"], 1e-4 - cost)  # no power measured: average of the others
        self.assertTrue(d.rev_detail["RVN"]["w_est"])
        lines = hs.ranking_lines({"revs": out, "btc_usd": 60000.0, "detail": d.rev_detail}, "PRL")
        self.assertIn(", rejected 5.0 %, 1000 W (-3.60$)  <- mining", lines[0])
        self.assertIn(", ~1000 W (-3.60$)", lines[1])
        d.btc_price = lambda: None  # no price: only the rejected shares
        self.assertAlmostEqual(d.net_revenues({"PRL": 2e-4})["PRL"], 2e-4 * 0.95)
        d = self.daemon(cost=0)
        self.assertAlmostEqual(d.net_revenues({"PRL": 2e-4})["PRL"], 2e-4 * 0.95)

    def test_sample_counts_shares_and_power(self):
        saved = (hs.time.time, hs.gpu_readings)
        try:
            hs.time.time = lambda: 10000.0
            hs.gpu_readings = lambda: [(250.0, 60, 1875), (260.0, 61, 1875)]
            d = self.daemon()
            d.WARMUP_SEC, d.tune, d.coins = 0, None, {"PRL": {}}
            d.oc_sig = lambda key: "hive"
            ch = FakeChild({"key": "PRL"}, None, 0)
            ch.started, ch.khs, d.child = 0, 5e11, ch
            m = d.state["measured"]["PRL"]
            ch.acc = 100
            d.sample()  # first sample: only marks the counters
            self.assertEqual((m["acc"], m["rej"]), (95, 5))
            self.assertEqual(m["w"], 0.9 * 1000 + 0.1 * 510)
            ch.acc = 140
            d.sample()
            self.assertEqual(m["acc"], 135)
            ch.acc = 3  # miner restarted: counters back to 0, nothing counted
            d.sample()
            self.assertEqual(m["acc"], 135)
        finally:
            hs.time.time, hs.gpu_readings = saved



class BenchNotice(unittest.TestCase):
    def test_message_after_the_next_check(self):
        sent = []
        saved = hs.hive_message
        try:
            hs.hive_message = lambda kind, text: sent.append(text)
            d = hs.Daemon.__new__(hs.Daemon)
            d.coins = {"PRL": {}, "QUANTUS": {}, "ZANO": {}}
            d.state = {"measured": {"QUANTUS": {"hs": 4.17e8, "w": 1052.4}, "ZANO": {"hs": 1.9e8}},
                       "bench_notify": ["QUANTUS", "ZANO"]}
            d.hashrate = lambda k: None
            d.announce_benches({"PRL": 1.32e-4, "QUANTUS": 1.0e-4}, 60000.0)
            self.assertEqual(sent[0], "hiveswitch: benchmark QUANTUS = 417.00 MH/s, 1052 W, 6.00$/day, "
                                      "#2 of 2 (top PRL 7.92$/day)")
            self.assertEqual(sent[1], "hiveswitch: benchmark ZANO = 190.00 MH/s, no profitability data yet")
            self.assertNotIn("bench_notify", d.state)
            d.state["bench_notify"] = ["QUANTUS"]
            d.announce_benches({"PRL": 1.32e-4, "QUANTUS": 2.0e-4}, None)
            self.assertEqual(sent[2], "hiveswitch: benchmark QUANTUS = 417.00 MH/s, 1052 W, "
                                      "0.00020000 BTC/day, #1 of 2")
        finally:
            hs.hive_message = saved


class BareTicker(unittest.TestCase):
    def test_unknown_ticker_alone_is_skipped(self):
        cfg = {"flight_sheet": {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krx1/w",
                                "algo": "pearlhash"}, "meta_coin": "PRL",
               "extra": {"coins": {"RVN": {}, "FOOCOIN": {}, "PRL": {"pool_fee_pct": 1}}}}  # JSON form
        coins = hs.build_coins(cfg, "w")
        self.assertEqual(sorted(coins), ["PRL", "RVN"])  # FOOCOIN would have mined PRL under its name
        self.assertEqual(coins["PRL"]["pool_fee_pct"], 1.0)

    def test_kryptex_quantus(self):
        cfg = {"flight_sheet": {"url": "stratum+ssl://prl-eu.kryptex.network:8048", "user": "krx1/w",
                                "algo": "pearlhash"}, "meta_coin": "PRL",
               "extra": hs.parse_simple_config("kryptex wallet=krx1/w coins=PRL,QUANTUS; coin QUANTUS fee=3")}
        q = hs.build_coins(cfg, "w")["QUANTUS"]
        self.assertEqual((q["algo"], q["miner"], q["url"]),
                         ("quantus", "krig", "stratum+ssl://qtc-eu.kryptex.network:8049"))
        self.assertEqual(q["user"], "krx1/w")
        self.assertEqual(q["pool_fee_pct"], 3.0)


class CliCommands(unittest.TestCase):
    """hs --profit / --status / --hiveos / --log: the API answers without curl."""

    def run_cli(self, argv):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = hs.main(argv)
        return code, out.getvalue()

    def test_no_option_prints_help(self):
        code, out = self.run_cli([])
        self.assertEqual(code, 0)
        for opt in ("--profit", "--status", "--hiveos", "--log", "--oc", "--bench-status"):
            self.assertIn(opt, out)

    def test_status_and_hiveos(self):
        urls = []
        saved = hs.http_get_json
        hs.http_get_json = lambda url, timeout=10: urls.append(url) or {"version": "x"}
        try:
            self.assertEqual(self.run_cli(["--status"]), (0, '{\n  "version": "x"\n}\n'))
            self.assertEqual(self.run_cli(["--hiveos", "--api-port", "1234"])[0], 0)
        finally:
            hs.http_get_json = saved
        self.assertEqual(urls, ["http://127.0.0.1:40210/status", "http://127.0.0.1:1234/hiveos"])

    def test_profit(self):
        class Resp(object):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"#1 PRL 6.5$/day\n"
        urls = []
        with mock.patch.object(hs.urllib.request, "urlopen", lambda url, timeout=10: urls.append(url) or Resp()):
            self.assertEqual(self.run_cli(["--profit"]), (0, "#1 PRL 6.5$/day\n"))
        self.assertEqual(urls, ["http://127.0.0.1:40210/profit"])

    def test_not_running(self):
        code, out = self.run_cli(["--status", "--api-port", "1"])
        self.assertEqual(code, 1)
        self.assertIn("is the miner running?", out)

    def test_log(self):
        calls = []
        with mock.patch.object(hs.os, "execvp", lambda exe, args: calls.append(args)), \
                mock.patch.object(hs.os.path, "exists", lambda path: True):
            self.run_cli(["--log"])
            self.run_cli(["--log", "200"])
        self.assertEqual(calls, [["tail", "-n", "50", "-f", hs.LOG_FILE], ["tail", "-n", "200", "-f", hs.LOG_FILE]])


class ShellCommands(unittest.TestCase):
    def test_install_commands(self):
        d = tempfile.mkdtemp()
        with mock.patch.object(hs.os, "name", "posix"), mock.patch.object(hs.shutil, "which", return_value=None):
            self.assertEqual(hs.install_commands(d), ["hiveswitch", "hs"])
            with open(os.path.join(d, "hs")) as f:
                body = f.read()
            self.assertIn(hs.COMMAND_MARK, body)
            self.assertIn('hiveswitch.py "$@"', body)
            with open(os.path.join(d, "hs"), "w") as f:  # an older one of ours: replaced
                f.write("#!/bin/sh\n# hiveswitch command (made by h-run.sh)\nexec python3 /x/hiveswitch.py\n")
            self.assertEqual(hs.install_commands(d), ["hiveswitch", "hs"])
            with open(os.path.join(d, "hs")) as f:
                self.assertEqual(f.read(), body)
            with open(os.path.join(d, "hs"), "w") as f:  # someone else's hs: left alone
                f.write("#!/bin/sh\necho mine\n")
            self.assertEqual(hs.install_commands(d), ["hiveswitch"])
            with open(os.path.join(d, "hs")) as f:
                self.assertEqual(f.read(), "#!/bin/sh\necho mine\n")
        d2 = tempfile.mkdtemp()
        with mock.patch.object(hs.os, "name", "posix"), mock.patch.object(hs.shutil, "which", return_value="/usr/bin/hs"):
            self.assertEqual(hs.install_commands(d2), ["hiveswitch"])  # another hs in the PATH


class StuckGpu(unittest.TestCase):
    """rig2, PRL tune: GPU1 hung (Xid 119, 154), the miner ignored the stop and nvtool failed."""

    def test_stop_never_raises(self):
        class Proc(object):
            pid, returncode = 4242, None

            def wait(self, timeout=None):
                raise hs.subprocess.TimeoutExpired("krig", timeout)

            def terminate(self):
                pass

            def kill(self):
                pass
        c = hs.Child.__new__(hs.Child)
        c.coin, c.proc = {"miner": "krig"}, Proc()
        c.alive = lambda: True
        with mock.patch.object(hs.os, "killpg", create=True):
            c.stop(timeout=0)  # no exception: the daemon keeps running

    def test_apply_oc_partial_failure(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            if len(calls) == 1:
                raise hs.subprocess.TimeoutExpired(cmd, 60)
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        with mock.patch.object(hs.shutil, "which", return_value="/usr/bin/nvtool"), \
                mock.patch.object(hs.subprocess, "run", run), \
                self.assertLogs(hs.log, "WARNING") as logs:
            self.assertFalse(hs.apply_oc({"core_lock": "1500", "pl": "280"}, "test"))
        self.assertTrue(any("partly applied" in x for x in logs.output))


if __name__ == "__main__":
    unittest.main()
