---
name: gold-timemachine
description: >-
  Gold Time Machine. Replays a gold (XAUUSD) or forex plan against the
  instrument's own recent MT5 bars: 10,000 simulated runs plus every past day
  the same rule would have fired, and prints the odds that take-profit comes
  before stop-loss, the odds of neither, average R and one honest verdict
  against the break-even win rate for the plan's RR. Handles a ~23-hour market
  (no 9:30-16:00 session), bid data plus spread. Use when the user says "gold
  time machine", "replay this gold trade", "odds of hitting TP", "probability
  TP before SL", "simulate this XAUUSD plan", "backtest this setup on gold",
  "RR 1:5 odds", or in Thai "โอกาสถึง TP", "จำลองไม้ทอง", "ไม้นี้ชนะกี่เปอร์เซ็นต์",
  "เล่นซ้ำไม้ทอง", "TP ก่อน SL กี่ %".
argument-hint: "[--data bars.csv.gz --side buy|sell --entry P --stop P --rr N --at 'YYYY-MM-DD HH:MM']"
---

# gold-timemachine

Slice 1 of the gold/forex fork. It answers one question: if the next hours play out
like gold's own recent history, how often does this plan hit TP before SL? It is a
replay of recent bars, **not a prediction**. Most leveraged traders lose money; a
good-looking replay does not change that. Read-only: it never sends an order.

`${CLAUDE_SKILL_DIR}` is this skill's folder. Python 3.8+, standard library only.

## Usage

```bash
python3 ${CLAUDE_SKILL_DIR}/goldtm.py run \
  --data bars.csv.gz --side buy --entry 4321.50 --stop 4316.20 --rr 5 \
  --at "2026-12-11 20:30" --tz Asia/Bangkok --horizon 24h
```

Options: `--target P` instead of `--rr`; `--lookback 120` (days); `--replays 10000`;
`--seed 19`; `--window 2` (bars either side of the time-of-day slot); `--point 0.001`;
`--spread <price>`; `--json`; `--write [PATH]` (default `trader/gold-timemachine.json`).
`--data` can also come from env `GOLDTM_DATA`; there is no built-in path.

Data: MT5 CSV `time,open,high,low,close,tick_volume,spread,real_volume`, `time` = UTC epoch
seconds of the bar **open**, prices are **bid**, `spread` in points. The timeframe (M1/M5/M15)
is detected from the bar spacing. The file is only opened for reading.

## Price convention (bid + spread)

- Spread price = `--spread`, else median(spread) x `--point` over the pool bars.
- **Buy** fills at the ask (the entry you type). SL/TP trigger on **bid**.
- **Sell** fills at the bid (the entry you type). SL/TP trigger on **ask = bid + spread**.
- A bar touching both SL and TP counts as **SL** (worst case); the count is reported.
- R: +RR at TP, -1 at SL, else mark-to-market at horizon end on the exit side, divided by risk.

## No look-ahead (hard rule)

Only bars whose close time (open + timeframe) is at or before `--at` are used, for both the
pool and the history. Changing any later bar cannot change any number.

## How it works

Pool: bars in the lookback become 4 ratios to the previous close (o/pc, h/pc, l/pc, c/pc),
only when the previous bar is exactly one timeframe earlier (gaps, the daily break and
weekends are not stitched). Replays draw from the same UTC time-of-day bucket (+/- window);
slots with no bars are closed-market slots and are skipped. History: every past day with a bar
closing at the same UTC time of day, same percentage SL/TP distances, walked on real bars.

The verdict compares TP-first among decided replays with break-even 1/(1+RR):
under 5 points = near break-even, 5-15 = leans, 15+ = strongly. The report printed is Thai.
