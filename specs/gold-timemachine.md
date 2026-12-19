# Gold Time Machine - spec (slice 1 of the gold/forex SMC fork)

**What's missing:** `trader-timemachine` only knows US stocks (Yahoo 5-minute bars,
9:30–16:00 New York sessions, 78 bars a day). Master J trades XAUUSD (SMC, M1+M15,
RR 1:5+) on a ~23-hour market. He needs the same question answered for gold:
*"If the next hours play out like gold's own recent history, how often does this plan hit
TP before SL?"*

**Rule for the whole fork:** add, don't rewrite. The 11 original skills stay as they are
(upstream lineage). New skills live next to them.

## Slice 1 - `gold-timemachine/`

New skill folder: `gold-timemachine/SKILL.md` + `gold-timemachine/goldtm.py`
(Python 3.8+, standard library only, like the rest of the repo).

### Input
```
python3 gold-timemachine/goldtm.py run \
  --data <path to MT5 bar CSV .csv or .csv.gz> \
  --side buy|sell --entry 4321.50 --stop 4316.20 (--target 4348.00 | --rr 5) \
  --at "2026-12-11 20:30" [--tz Asia/Bangkok] \
  [--horizon 24h] [--lookback 120] [--replays 10000] [--seed 19] [--window 2] \
  [--point 0.001] [--spread <price>] [--json] [--write PATH]
```
- `--data` may also come from env `GOLDTM_DATA`. No machine-specific default path in code.
- CSV columns (MT5 export): `time,open,high,low,close,tick_volume,spread,real_volume`
  where `time` is UTC epoch seconds of the bar open, prices are **bid**, `spread` is in points.
- The timeframe is detected from the median spacing of the bars (M1/M5/M15/...).
- The data file is opened read-only. The tool never writes next to the data.

### Price convention (bid data + spread)
- Spread price = `--spread` if given, else median(`spread`) × `--point` over the pool bars.
- **Buy:** fills at ask = entry as given by the user (the user types the price they'd pay).
  SL/TP trigger on **bid**: SL if bar low ≤ stop, TP if bar high ≥ target.
- **Sell:** fills at bid = entry as given. SL/TP trigger on **ask = bid + spread**:
  SL if bar high + spread ≥ stop, TP if bar low + spread ≤ target.
- A bar that touches both SL and TP counts as **SL** (worst case). Count these "ambiguous"
  bars and report the number.
- R: +RR at TP, −1 at SL, otherwise (mark-to-market at horizon end on the exit side) / risk.

### No look-ahead (hard rule)
Only bars whose **close time ≤ the entry time** may be used for the pool and the history.
Changing any bar after `--at` must not change any output number (there is a test for this).

### The pool (Monte Carlo)
- Use bars in `[at − lookback days, at)`. Turn each bar into 4 ratios to the previous bar's
  close: o/pc, h/pc, l/pc, c/pc - **only if** the previous bar is exactly one timeframe earlier
  (gaps, the daily break and weekends are not stitched together).
- Bucket by UTC minute-of-day. A replay step at time-of-day *m* draws uniformly from buckets
  *m ± window bars*.
- Time-of-day slots that have no bars in the pool are market-closed slots: the replay clock
  skips them (no bar is drawn, no time passes for SL/TP).
- One replay: start at the entry price, walk bar by bar until SL, TP or horizon end.
  `--horizon` counts wall-clock time from the entry (e.g. `24h`, `8h`, `90m`).
- 10,000 replays (default), seeded RNG → identical output for the same inputs.

### The history (what really happened)
For every past day in the lookback that has a bar closing at the same UTC time-of-day as
the entry: enter at that bar's close (buy → close + spread as the ask), put SL and TP at the
**same percentage distance** from entry as the user's plan, then walk the real bars forward
(with the same trigger rules) until SL/TP/horizon. Report counts: TP first / SL first /
still open, plus the list of the last 10 with date and R.

### Output (Thai, default text)
- The plan in one line (side, entry, SL, TP, RR, risk in $ per 0.01 lot is out of scope here).
- Monte Carlo: % TP first, % SL first, % still open at horizon, average R, R percentiles.
- Break-even win rate for this RR = 1/(1+RR) (RR 5 → 16.7 %).
- History: N days, TP/SL/open counts, average R.
- One-line verdict using the original's logic (compare TP-first among decided replays with
  break-even: <5 pts = close to break-even, 5–15 = leans, ≥15 = strongly).
- Fixed warning: this is a replay of gold's own recent bars, not a prediction.
- `--json` prints the machine-readable document; `--write` saves it (default `trader/gold-timemachine.json`).

### Out of scope for slice 1
SMC setup detection (BOS/CHoCH/OB) - slice 2 (scanner). Lot size - slice 3. Any order
sending - never (MT5 is read-only for us). Forex pairs other than gold work if the CSV has
the same columns, but are not verified in this slice.

## Acceptance (Gate B evidence)
1. `python3 -m unittest discover -s tests` - the original 315 tests still run (1 known
   date-rot failure in `test_entry` predates the fork) **plus** new `tests/test_goldtm.py`:
   - synthetic path → exact known TP/SL/open outcome (buy and sell, spread applied on sell)
   - tie bar → SL, ambiguous counter = 1
   - no-look-ahead: mutating bars after `--at` leaves the JSON output byte-identical
   - gap bars are not used as ratios
   - same seed → identical output; empty pool → clear error, exit code ≠ 0
2. Real run on XAUUSDc M5 (Master J's data, read-only) prints a full report.
3. An independent replicator recomputes the **history** counts straight from the CSV with its
   own code and gets the same TP/SL/open numbers.
