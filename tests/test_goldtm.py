import contextlib
import gzip
import io
import json
import os
import tempfile
import unittest

from _load import load

g = load("gold-timemachine", "goldtm")

TF = 300
BASE = 1_700_006_400            # a UTC midnight (divisible by 86400)
assert BASE % 86400 == 0
AT = BASE + 5 * 86400 + 12 * 3600   # day 5, 12:00 UTC


def write_csv(path, rows, gz=False):
    opener = gzip.open if gz else open
    with opener(path, "wt", encoding="utf-8") as fh:
        fh.write("time,open,high,low,close,tick_volume,spread,real_volume\n")
        for t, o, h, l, c, sp in rows:
            fh.write("%d,%.3f,%.3f,%.3f,%.3f,10,%d,0\n" % (t, o, h, l, c, sp))


def synth_rows(days=6, start_day=0, wobble=0.4):
    """Deterministic M5 bars, all 24h of each day, price drifts in a small saw."""
    rows = []
    price = 2000.0
    n = 0
    for d in range(start_day, days):
        for k in range(288):
            t = BASE + d * 86400 + k * TF
            step = wobble if (n % 7) < 4 else -wobble
            o = price
            c = price + step
            rows.append((t, o, max(o, c) + 0.1, min(o, c) - 0.1, c, 200))
            price = c
            n += 1
    return rows


def cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = g.main(argv)
    return rc, out.getvalue(), err.getvalue()


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "bars.csv")

    def args(self, **kw):
        a = ["run", "--data", self.path, "--side", "buy", "--entry", "2000.5", "--stop", "1998",
             "--rr", "2", "--at", "2023-11-19 12:00" if False else g.datetime.utcfromtimestamp(AT).strftime("%Y-%m-%d %H:%M"),
             "--horizon", "4h", "--lookback", "10", "--replays", "300", "--json"]
        for k, v in kw.items():
            a += ["--" + k, str(v)]
        return a


class WalkOutcomes(unittest.TestCase):
    def bars(self, *hl):
        return [(i * TF, 100, h, l, (h + l) / 2) for i, (h, l) in enumerate(hl)]

    def test_buy_tp(self):
        out, r, amb = g.walk(self.bars((100.5, 99.8), (101.2, 100.1), (103.5, 100.9)),
                             "buy", 100.0, 99.0, 103.0, 0.3, 3.0)
        self.assertEqual((out, r, amb), ("tp", 3.0, 0))

    def test_buy_sl(self):
        out, r, amb = g.walk(self.bars((100.5, 99.8), (100.2, 98.9)), "buy", 100.0, 99.0, 103.0, 0.3, 3.0)
        self.assertEqual((out, r, amb), ("sl", -1.0, 0))

    def test_sell_tp_uses_ask(self):
        # sell 100, stop 101, target 97, spread 0.3: low 96.8 -> ask 97.1 > 97: NOT yet
        out, _, _ = g.walk(self.bars((100.2, 96.8)), "sell", 100.0, 101.0, 97.0, 0.3, 3.0)
        self.assertEqual(out, "open")
        out, r, _ = g.walk(self.bars((100.2, 96.8), (99.0, 96.6)), "sell", 100.0, 101.0, 97.0, 0.3, 3.0)
        self.assertEqual((out, r), ("tp", 3.0))     # 96.6 + 0.3 = 96.9 <= 97

    def test_sell_sl_uses_ask(self):
        # bid high 100.8 < stop 101 but ask 101.1 >= 101 -> SL
        out, r, _ = g.walk(self.bars((100.8, 99.5)), "sell", 100.0, 101.0, 97.0, 0.3, 3.0)
        self.assertEqual((out, r), ("sl", -1.0))

    def test_buy_ignores_spread(self):
        out, _, _ = g.walk(self.bars((102.8, 99.2)), "buy", 100.0, 99.0, 103.0, 0.3, 3.0)
        self.assertEqual(out, "open")

    def test_open_marks_to_market_on_exit_side(self):
        # buy exits at bid: close 100.5, risk 1 -> +0.5 ; sell exits at ask: (100 - (99.5+0.3)) = +0.2
        b = [(0, 100, 100.6, 99.8, 100.5)]
        self.assertAlmostEqual(g.walk(b, "buy", 100.0, 99.0, 103.0, 0.3, 3.0)[1], 0.5)
        b = [(0, 100, 100.2, 99.4, 99.5)]
        self.assertAlmostEqual(g.walk(b, "sell", 100.0, 101.0, 97.0, 0.3, 3.0)[1], 0.2)

    def test_tie_bar_is_stop_and_counted(self):
        out, r, amb = g.walk(self.bars((103.5, 98.5)), "buy", 100.0, 99.0, 103.0, 0.3, 3.0)
        self.assertEqual((out, r, amb), ("sl", -1.0, 1))

    def test_plan_validation(self):
        with self.assertRaises(g.GoldError):
            g.validate_plan("buy", 100, 101, None, 2)      # stop above a buy
        t, rr, risk = g.validate_plan("sell", 100, 101, None, 5)
        self.assertEqual((t, rr, risk), (95.0, 5, 1.0))


class McStartsOnBid(unittest.TestCase):
    FLAT = [(1.0, 1.0, 1.0, 1.0)]

    def mc(self, side, entry, stop, target, rr, spread):
        n = g.DAY // TF
        has = [True] * n
        draws = [self.FLAT] * n
        return g.monte_carlo(has, draws, TF, side, entry, stop, target, rr, spread,
                             BASE, 3600, 50, 1)

    def test_buy_replay_starts_at_bid_so_wide_spread_hits_sl(self):
        # ask 100, spread 1 -> bid 99 <= stop 99.5: SL on the first bar (old code: stayed open)
        r = self.mc("buy", 100.0, 99.5, 102.5, 5.0, 1.0)
        self.assertEqual((r["p_stop"], r["p_target"], r["p_open"]), (1.0, 0.0, 0.0))

    def test_buy_open_marks_from_bid_start(self):
        # bid 99, flat, stop 98: open; exit bid 99 vs ask entry 100, risk 2 -> -0.5R (old code: 0.0)
        r = self.mc("buy", 100.0, 98.0, 104.0, 2.0, 1.0)
        self.assertEqual(r["p_open"], 1.0)
        self.assertAlmostEqual(r["avg_R"], -0.5)

    def test_sell_still_starts_at_bid(self):
        # sell fills at bid 100; flat bid, ask 101 >= stop 100.5 -> SL
        r = self.mc("sell", 100.0, 100.5, 97.5, 5.0, 1.0)
        self.assertEqual(r["p_stop"], 1.0)
        r = self.mc("sell", 100.0, 102.0, 96.0, 2.0, 1.0)
        self.assertEqual(r["p_open"], 1.0)
        self.assertAlmostEqual(r["avg_R"], -0.5)   # (100 - (100+1)) / 2


class Pool(unittest.TestCase):
    def test_gap_bars_not_used_as_ratios(self):
        # 3 consecutive bars, a gap, then 2 consecutive bars
        t0 = BASE
        bars = [(t0 + i * TF, 10, 11, 9, 10, 0) for i in range(3)]
        bars += [(t0 + 10 * TF + i * TF, 10, 11, 9, 10, 0) for i in range(2)]
        has, by_slot = g.build_pool(bars, TF)
        # ratios: bar1,bar2 (follow a bar one TF earlier) and bar 2nd of the pair = 3; the first bar
        # of each run and the post-gap bar yield none
        self.assertEqual(sum(len(x) for x in by_slot), 3)
        self.assertTrue(has[10])           # a slot with a bar but no ratio is still "open"
        self.assertEqual(len(by_slot[10]), 0)

    def test_closed_bars_cut_at_close_time(self):
        bars = [(BASE + i * TF, 1, 1, 1, 1, 0) for i in range(10)]
        at = BASE + 5 * TF                       # bar 4 closes exactly at `at`; bar 5 opens at `at`
        cb, tf = g.closed_bars(bars, at)
        self.assertEqual(tf, TF)
        self.assertEqual(cb[-1][0], BASE + 4 * TF)


class EndToEnd(Fixture):
    def test_no_look_ahead_byte_identical(self):
        rows = synth_rows(days=8)
        write_csv(self.path, rows)
        rc, a, _ = cli(self.args())
        self.assertEqual(rc, 0)
        mutated = [r if r[0] < AT else (r[0], r[1] * 3, r[2] * 5, r[3] * 0.2, r[4] * 0.1, 999) for r in rows]
        mutated += [(AT + 400 * TF + i * TF, 1, 9999, 0.01, 5, 3) for i in range(20)]
        p2 = os.path.join(self.tmp.name, "mut.csv")
        write_csv(p2, mutated)
        a2 = self.args()
        a2[a2.index("--data") + 1] = p2
        rc, b, _ = cli(a2)
        self.assertEqual(rc, 0)
        self.assertEqual(a, b)

    def test_straddling_bar_is_ignored(self):
        rows = synth_rows(days=8)
        write_csv(self.path, rows)
        _, a, _ = cli(self.args(at="2023-11-19 12:03") if False else self.args())
        # a bar opening before `at` but closing after it must not be used: move `at` 1 minute into a bar
        at_mid = g.datetime.utcfromtimestamp(AT + 60).strftime("%Y-%m-%d %H:%M")
        a_mid = self.args()
        a_mid[a_mid.index("--at") + 1] = at_mid
        rc, out, _ = cli(a_mid)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["pool"]["last_close_utc"],
                         g.datetime.utcfromtimestamp(AT).strftime("%Y-%m-%d %H:%M"))

    def test_same_seed_identical_and_different_seed_differs(self):
        write_csv(self.path, synth_rows(days=8))
        _, a, _ = cli(self.args())
        _, b, _ = cli(self.args())
        self.assertEqual(a, b)
        _, c, _ = cli(self.args(seed=5))
        self.assertNotEqual(a, c)

    def test_json_parses_and_plain_report_is_thai(self):
        write_csv(self.path, synth_rows(days=8), gz=False)
        _, out, _ = cli(self.args())
        doc = json.loads(out)
        self.assertAlmostEqual(doc["monte_carlo"]["p_target"] + doc["monte_carlo"]["p_stop"]
                               + doc["monte_carlo"]["p_open"], 1.0)
        self.assertAlmostEqual(doc["break_even_win_rate"], 1 / 3.0)
        a = [x for x in self.args() if x != "--json"]
        rc, text, _ = cli(a)
        self.assertEqual(rc, 0)
        self.assertIn("สรุป:", text)
        self.assertIn("ไม่ใช่คำพยากรณ์", text)

    def test_gz_input_and_env_data(self):
        gz = os.path.join(self.tmp.name, "b.csv.gz")
        write_csv(gz, synth_rows(days=8), gz=True)
        a = self.args()
        i = a.index("--data")
        del a[i:i + 2]
        os.environ["GOLDTM_DATA"] = gz
        try:
            rc, out, _ = cli(a)
        finally:
            del os.environ["GOLDTM_DATA"]
        self.assertEqual(rc, 0)
        self.assertGreater(json.loads(out)["pool"]["bars"], 1000)

    def test_empty_pool_is_clear_error(self):
        # all bars are AFTER `at`
        write_csv(self.path, [r for r in synth_rows(days=8) if r[0] >= AT + 3600])
        rc, out, err = cli(self.args())
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("ข้อผิดพลาด", err)

    def test_missing_data_errors(self):
        rc, _, err = cli(self.args(data="/nonexistent/x.csv"))
        self.assertNotEqual(rc, 0)
        self.assertIn("ไม่พบไฟล์", err)

    def test_history_counts_match_hand_count(self):
        # flat price except a spike: every day at 13:00..13:05 bars rise strongly -> TP every day
        rows = []
        for d in range(0, 6):
            for k in range(288):
                t = BASE + d * 86400 + k * TF
                p = 2000.0
                if d >= 0 and (12 * 12 + 1) <= k <= (12 * 12 + 3):     # bars opening 12:05-12:15
                    p = 2000.0 + 10
                rows.append((t, p, p + 0.05, p - 0.05, p, 0))
        write_csv(self.path, rows)
        # entry at 12:00 each day (close of bar opening 11:55 = 2000.0), buy, spread 0, TP +2.0 (rr 2, risk 1)
        a = self.args(entry=2000.0, stop=1999.0, spread=0)
        rc, out, _ = cli(a)
        self.assertEqual(rc, 0)
        h = json.loads(out)["history"]
        self.assertEqual(h["days"], 5)               # days 0..4 (day 5 is `at` itself and excluded)
        self.assertEqual((h["target_first"], h["stop_first"], h["open"]), (5, 0, 0))

    def test_history_excludes_windows_that_run_past_at(self):
        rows = []
        for d in range(0, 6):
            for k in range(288):
                p = 2000.0 + (10 if (12 * 12 + 1) <= k <= (12 * 12 + 3) else 0)
                rows.append((BASE + d * 86400 + k * TF, p, p + 0.05, p - 0.05, p, 0))
        write_csv(self.path, rows)
        rc, out, _ = cli(self.args(entry=2000.0, stop=1999.0, spread=0, horizon="48h"))
        self.assertEqual(rc, 0)
        h = json.loads(out)["history"]
        # entries at 12:00 of days 0..4; 48h windows end <= at only for days 0..3
        self.assertEqual(h["days"], 4)
        self.assertEqual(h["excluded_incomplete"], 1)
        self.assertEqual((h["target_first"], h["stop_first"], h["open"]), (4, 0, 0))

    def test_write_flag(self):
        write_csv(self.path, synth_rows(days=8))
        out = os.path.join(self.tmp.name, "sub", "o.json")
        rc, _, _ = cli(self.args(write=out))
        self.assertEqual(rc, 0)
        with open(out, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["tool"], "gold-timemachine")

    def test_data_file_untouched(self):
        write_csv(self.path, synth_rows(days=8))
        before = (os.path.getsize(self.path), os.path.getmtime(self.path), os.listdir(self.tmp.name))
        cli(self.args())
        self.assertEqual(before, (os.path.getsize(self.path), os.path.getmtime(self.path),
                                  os.listdir(self.tmp.name)))


if __name__ == "__main__":
    unittest.main()
