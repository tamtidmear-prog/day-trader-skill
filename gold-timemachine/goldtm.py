#!/usr/bin/env python3
"""gold-timemachine: replay a gold (XAUUSD) plan against gold's own recent bars.

Standard library only (Python 3.8+). Bars are MT5 exports: time (UTC epoch seconds of
the bar OPEN), open, high, low, close (all BID), spread (points).  See SKILL.md.

  python3 goldtm.py run --data bars.csv.gz --side buy --entry 4321.5 --stop 4316.2 \
      --rr 5 --at "2026-12-11 20:30" --tz Asia/Bangkok --horizon 24h

This is a replay of the instrument's own recent bars, not a prediction.
"""

import argparse
import csv
import gzip
import json
import math
import os
import random
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone

DAY = 86400
COIN_FLIP = 0.05   # < 5 points from break-even
STRONG = 0.15      # >= 15 points from break-even
DEFAULT_WRITE = os.path.join("trader", "gold-timemachine.json")
WARNING = ("นี่คือการเล่นซ้ำจากแท่งราคาของทองเองในช่วงที่ผ่านมา ไม่ใช่คำพยากรณ์ "
           "อดีตไม่รับประกันอนาคต และไม่ใช่คำแนะนำการลงทุน")


class GoldError(Exception):
    pass


# ---------------------------------------------------------------- parsing

def parse_tz(name):
    """Timezone name (IANA, needs zoneinfo), 'UTC', or a fixed offset like +07:00."""
    if not name or name.upper() in ("UTC", "Z"):
        return timezone.utc
    m = re.fullmatch(r"([+-])(\d{1,2})(?::?(\d{2}))?", name.strip())
    if m:
        off = timedelta(hours=int(m.group(2)), minutes=int(m.group(3) or 0))
        return timezone(-off if m.group(1) == "-" else off)
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        raise GoldError("ไม่รู้จักโซนเวลา %r (ใช้ชื่อ IANA เช่น Asia/Bangkok หรือ +07:00)" % name)


def parse_at(text, tzname):
    tz = parse_tz(tzname)
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(text.strip(), fmt)
            break
        except ValueError:
            dt = None
    if dt is None:
        raise GoldError('--at ต้องเป็นรูปแบบ "YYYY-MM-DD HH:MM" (ได้รับ %r)' % text)
    return int(dt.replace(tzinfo=tz).timestamp())


def parse_duration(text):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([mhd])\s*", text or "")
    if not m:
        raise GoldError("--horizon ต้องเป็นเช่น 90m, 8h, 24h, 2d (ได้รับ %r)" % text)
    secs = int(float(m.group(1)) * {"m": 60, "h": 3600, "d": DAY}[m.group(2)])
    if secs <= 0:
        raise GoldError("--horizon ต้องมากกว่า 0")
    return secs


def fmt_ts(epoch, tz):
    return datetime.fromtimestamp(epoch, tz).strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------- data

def load_bars(path, t_from, t_to):
    """Read bars with t_from <= open time < t_to. Read-only. Returns sorted list of
    (t, open, high, low, close, spread_points)."""
    if not path or not os.path.isfile(path):
        raise GoldError("ไม่พบไฟล์ข้อมูล: %s" % path)
    opener = gzip.open if path.endswith(".gz") else open
    rows = []
    with opener(path, "rt", encoding="utf-8", newline="") as fh:
        header = fh.readline().strip().split(",")
        need = ["time", "open", "high", "low", "close", "spread"]
        if any(c not in header for c in need):
            raise GoldError("CSV ต้องมีคอลัมน์ %s" % ",".join(need))
        idx = [header.index(c) for c in need]
        for line in fh:
            head = line.split(",", 1)[0]
            try:
                t = int(head)
            except ValueError:
                continue
            if t < t_from or t >= t_to:
                continue
            parts = line.rstrip("\r\n").split(",")
            try:
                v = [float(parts[i]) for i in idx[1:]]
            except (ValueError, IndexError):
                continue
            rows.append((t, v[0], v[1], v[2], v[3], v[4]))
    rows.sort(key=lambda r: r[0])
    return rows


def detect_tf(bars):
    diffs = [b[0] - a[0] for a, b in zip(bars, bars[1:]) if b[0] > a[0]]
    if not diffs:
        raise GoldError("ข้อมูลไม่พอสำหรับหาไทม์เฟรม")
    tf = int(statistics.median(diffs))
    if tf <= 0 or DAY % tf:
        raise GoldError("ไทม์เฟรมที่ตรวจพบ (%d วินาที) หาร 1 วันไม่ลงตัว" % tf)
    return tf


def closed_bars(bars, at):
    """Only bars whose CLOSE time <= at. The timeframe comes from bars that opened before
    `at`, so nothing at or after `at` can influence anything."""
    before = [b for b in bars if b[0] < at]
    if len(before) < 2:
        return [], None
    tf = detect_tf(before)
    return [b for b in before if b[0] + tf <= at], tf


def build_pool(bars, tf):
    """bars (closed, sorted) -> (slot_has_bars, ratios_by_slot).
    ratios: (o/pc, h/pc, l/pc, c/pc), only when the previous bar is exactly one timeframe
    earlier (gaps, the daily break and weekends are never stitched together)."""
    nslots = DAY // tf
    has = [False] * nslots
    by_slot = [[] for _ in range(nslots)]
    prev = None
    for b in bars:
        slot = (b[0] % DAY) // tf
        has[slot] = True
        if prev is not None and b[0] - prev[0] == tf and prev[4] > 0:
            pc = prev[4]
            by_slot[slot].append((b[1] / pc, b[2] / pc, b[3] / pc, b[4] / pc))
        prev = b
    return has, by_slot


def slot_draws(by_slot, window):
    n = len(by_slot)
    out = []
    for s in range(n):
        merged = []
        for d in range(-window, window + 1):
            merged.extend(by_slot[(s + d) % n])
        out.append(merged)
    return out


# ---------------------------------------------------------------- trade logic

def check_bar(side, high, low, spread, stop, target):
    """-> 'sl' | 'tp' | 'both' | None.  Bar prices are BID.
    buy : SL/TP trigger on bid.   sell: SL/TP trigger on ask = bid + spread."""
    if side == "buy":
        sl, tp = low <= stop, high >= target
    else:
        sl, tp = high + spread >= stop, low + spread <= target
    if sl and tp:
        return "both"
    return "sl" if sl else ("tp" if tp else None)


def mark_r(side, entry, risk, close, spread):
    """Mark-to-market R on the exit side (buy exits at bid, sell exits at ask)."""
    if side == "buy":
        return (close - entry) / risk
    return (entry - (close + spread)) / risk


def walk(bars, side, entry, stop, target, spread, rr):
    """Walk real bars in order. -> (outcome, R, ambiguous 0/1).  Tie bar counts as SL."""
    risk = abs(entry - stop)
    last_close = None
    for (_t, _o, h, l, c) in bars:
        hit = check_bar(side, h, l, spread, stop, target)
        if hit == "tp":
            return "tp", rr, 0
        if hit in ("sl", "both"):
            return "sl", -1.0, 1 if hit == "both" else 0
        last_close = c
    if last_close is None:
        return "open", 0.0, 0
    return "open", mark_r(side, entry, risk, last_close, spread), 0


def validate_plan(side, entry, stop, target, rr):
    if side not in ("buy", "sell"):
        raise GoldError("--side ต้องเป็น buy หรือ sell")
    if entry <= 0 or stop <= 0:
        raise GoldError("ราคาต้องมากกว่า 0")
    risk = abs(entry - stop)
    if risk <= 0:
        raise GoldError("entry กับ stop ต้องไม่เท่ากัน")
    if (side == "buy" and stop >= entry) or (side == "sell" and stop <= entry):
        raise GoldError("stop อยู่ผิดด้าน: buy ต้อง stop < entry, sell ต้อง stop > entry")
    if target is None and rr is None:
        raise GoldError("ต้องใส่ --target หรือ --rr อย่างใดอย่างหนึ่ง")
    if target is None:
        if rr <= 0:
            raise GoldError("--rr ต้องมากกว่า 0")
        target = entry + rr * risk if side == "buy" else entry - rr * risk
    else:
        if (side == "buy" and target <= entry) or (side == "sell" and target >= entry):
            raise GoldError("target อยู่ผิดด้าน: buy ต้อง target > entry, sell ต้อง target < entry")
        rr = abs(target - entry) / risk
    return target, rr, risk


# ---------------------------------------------------------------- Monte Carlo

def percentile(sorted_vals, p):
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * p / 100.0
    lo, hi = int(math.floor(k)), int(math.ceil(k))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def monte_carlo(has, draws, tf, side, entry, stop, target, rr, spread, at, horizon, replays, seed):
    rng = random.Random(seed)
    nslots = DAY // tf
    start = -(-at // tf) * tf
    steps = horizon // tf
    risk = abs(entry - stop)
    plan = []  # slot per step, None = closed / nothing to draw
    for k in range(steps):
        s = ((start + k * tf) % DAY) // tf
        plan.append(s if (has[s] and draws[s]) else None)
    n_tp = n_sl = n_open = n_amb = 0
    rs = []
    for _ in range(replays):
        pc = entry - spread if side == "buy" else entry   # bars are BID; a buy fills at the ask
        out = None
        for s in plan:
            if s is None:
                continue
            ro, rh, rl, rc = rng.choice(draws[s])
            o, c = pc * ro, pc * rc
            h = max(pc * rh, o, c)
            l = min(pc * rl, o, c)
            hit = check_bar(side, h, l, spread, stop, target)
            if hit is not None:
                out = hit
                break
            pc = c
        if out == "tp":
            n_tp += 1
            rs.append(rr)
        elif out in ("sl", "both"):
            n_sl += 1
            rs.append(-1.0)
            if out == "both":
                n_amb += 1
        else:
            n_open += 1
            rs.append(mark_r(side, entry, risk, pc, spread))
    rs.sort()
    n = float(replays)
    return {
        "replays": replays, "seed": seed, "steps": steps,
        "p_target": n_tp / n, "p_stop": n_sl / n, "p_open": n_open / n,
        "n_target": n_tp, "n_stop": n_sl, "n_open": n_open, "ambiguous": n_amb,
        "avg_R": sum(rs) / n,
        "R_percentiles": {str(p): percentile(rs, p) for p in (5, 25, 50, 75, 95)},
    }


# ---------------------------------------------------------------- history

def history(bars, tf, at, lookback_days, horizon, side, entry, stop, target, spread):
    """Same rule on every past day: enter at the close of the bar that closes at the same UTC
    time-of-day as `at`, same percentage SL/TP distances, walk the real (closed) bars."""
    stop_pct = abs(entry - stop) / entry
    tgt_pct = abs(target - entry) / entry
    rr = tgt_pct / stop_pct
    tod = at % DAY
    lo = at - lookback_days * DAY
    times = [b[0] for b in bars]
    import bisect
    results = []
    n_tp = n_sl = n_open = n_amb = excluded = 0
    for i, b in enumerate(bars):
        close_t = b[0] + tf
        if close_t % DAY != tod or close_t <= lo or close_t >= at:
            continue
        if close_t + horizon > at:      # window runs past `at`: would be a truncated walk, not a real "open"
            excluded += 1
            continue
        e = b[4] + spread if side == "buy" else b[4]
        if side == "buy":
            sl, tp = e * (1 - stop_pct), e * (1 + tgt_pct)
        else:
            sl, tp = e * (1 + stop_pct), e * (1 - tgt_pct)
        j = bisect.bisect_left(times, close_t)
        k = bisect.bisect_left(times, close_t + horizon)
        fwd = [(x[0], x[1], x[2], x[3], x[4]) for x in bars[j:k]]
        if not fwd:
            continue
        out, r, amb = walk(fwd, side, e, sl, tp, spread, rr)
        n_amb += amb
        if out == "tp":
            n_tp += 1
        elif out == "sl":
            n_sl += 1
        else:
            n_open += 1
        results.append({"date": datetime.fromtimestamp(close_t, timezone.utc).strftime("%Y-%m-%d"),
                        "outcome": out, "R": round(r, 4)})
    nd = len(results)
    return {
        "days": nd, "excluded_incomplete": excluded, "target_first": n_tp, "stop_first": n_sl, "open": n_open, "ambiguous": n_amb,
        "avg_R": (sum(x["R"] for x in results) / nd) if nd else None,
        "last10": results[-10:],
    }


# ---------------------------------------------------------------- verdict

def lean(p_target, p_stop, rr):
    if p_target + p_stop <= 0:
        return None
    share, even = p_target / (p_target + p_stop), 1.0 / (1.0 + rr)
    return share - even, share, even


def verdict(mc, rr):
    lv = lean(mc["p_target"], mc["p_stop"], rr)
    if lv is None:
        return "ไม่มีรอบจำลองไหนชน TP หรือ SL ภายในเวลาที่กำหนด ราคา ณ สิ้นสุดเวลาเป็นตัวตัดสินทั้งหมด"
    d, share, even = lv
    if abs(d) < COIN_FLIP:
        head = "ใกล้จุดคุ้มทุน"
    elif abs(d) < STRONG:
        head = "เอนไปทาง TP" if d > 0 else "เอนไปทาง SL"
    else:
        head = "เอนไปทาง TP อย่างชัดเจน" if d > 0 else "เอนไปทาง SL อย่างชัดเจน"
    return ("%s: ในรอบที่ชนฝั่งใดฝั่งหนึ่ง ถึง TP ก่อน %.1f%% เทียบกับจุดคุ้มทุน %.1f%% (ต่าง %+.1f จุด)"
            % (head, 100 * share, 100 * even, 100 * d))


# ---------------------------------------------------------------- run

def run(args):
    data = args.data or os.environ.get("GOLDTM_DATA")
    if not data:
        raise GoldError("ต้องระบุ --data หรือตัวแปรแวดล้อม GOLDTM_DATA")
    if not 1 <= args.replays <= 1000000:
        raise GoldError("--replays ต้องอยู่ระหว่าง 1 ถึง 1,000,000")
    if not 0 <= args.window <= 20:
        raise GoldError("--window ต้องอยู่ระหว่าง 0 ถึง 20 แท่ง")
    if args.lookback <= 0:
        raise GoldError("--lookback ต้องมากกว่า 0")
    at = parse_at(args.at, args.tz)
    horizon = parse_duration(args.horizon)
    target, rr, risk = validate_plan(args.side, args.entry, args.stop, args.target, args.rr)

    raw = load_bars(data, at - int((args.lookback + 2) * DAY), at)
    bars, tf = closed_bars(raw, at)
    pool_bars = [b for b in bars if b[0] >= at - args.lookback * DAY]
    if tf is None or len(pool_bars) < 2:
        raise GoldError("ไม่มีแท่งราคาที่ปิดแล้วก่อน %s ในช่วง lookback %g วัน" % (args.at, args.lookback))
    has, by_slot = build_pool(pool_bars, tf)
    n_ratios = sum(len(x) for x in by_slot)
    if n_ratios == 0:
        raise GoldError("pool ว่าง: ไม่มีแท่งต่อเนื่องให้คำนวณอัตราส่วน")
    if args.spread is not None:
        spread = args.spread
    else:
        spread = statistics.median(b[5] for b in pool_bars) * args.point
    draws = slot_draws(by_slot, args.window)
    mc = monte_carlo(has, draws, tf, args.side, args.entry, args.stop, target, rr, spread,
                     at, horizon, args.replays, args.seed)
    hist = history(pool_bars, tf, at, args.lookback, horizon, args.side, args.entry, args.stop,
                   target, spread)
    be = 1.0 / (1.0 + rr)
    doc = {
        "tool": "gold-timemachine",
        "plan": {"side": args.side, "entry": args.entry, "stop": args.stop,
                 "target": round(target, 5), "rr": round(rr, 4), "risk": round(risk, 5)},
        "at_utc": datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "horizon_minutes": horizon // 60,
        "timeframe_seconds": tf,
        "spread_price": round(spread, 5),
        "lookback_days": args.lookback,
        "window": args.window,
        "pool": {"bars": len(pool_bars), "ratios": n_ratios,
                 "first_bar_utc": datetime.fromtimestamp(pool_bars[0][0], timezone.utc).strftime("%Y-%m-%d %H:%M"),
                 "last_close_utc": datetime.fromtimestamp(pool_bars[-1][0] + tf, timezone.utc).strftime("%Y-%m-%d %H:%M")},
        "monte_carlo": mc,
        "break_even_win_rate": be,
        "history": hist,
        "verdict": verdict(mc, rr),
        "warning": WARNING,
    }
    return doc


def render(doc, tzname):
    tz = parse_tz(tzname)
    p, mc, h = doc["plan"], doc["monte_carlo"], doc["history"]
    at_local = datetime.strptime(doc["at_utc"], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    side = "ซื้อ (buy)" if p["side"] == "buy" else "ขาย (sell)"
    L = []
    L.append("แผน: %s เข้า %.3f  SL %.3f  TP %.3f  RR 1:%.2f  (เสี่ยง %.3f ต่อ 1 หน่วยราคา)"
             % (side, p["entry"], p["stop"], p["target"], p["rr"], p["risk"]))
    L.append("เวลาเข้า: %s (%s)  |  ระยะเวลา %g ชม.  |  ไทม์เฟรม M%d  |  สเปรด %.3f"
             % (at_local.astimezone(tz).strftime("%Y-%m-%d %H:%M"), tzname or "UTC",
                doc["horizon_minutes"] / 60.0, doc["timeframe_seconds"] // 60, doc["spread_price"]))
    L.append("ข้อมูลที่ใช้: %d แท่ง (%s ถึง %s UTC) ย้อนหลัง %g วัน ใช้เฉพาะแท่งที่ปิดแล้วก่อนเวลาเข้า"
             % (doc["pool"]["bars"], doc["pool"]["first_bar_utc"], doc["pool"]["last_close_utc"], doc["lookback_days"]))
    L.append("")
    L.append("Monte Carlo (%d รอบ, seed %d)" % (mc["replays"], mc["seed"]))
    L.append("  ถึง TP ก่อน : %5.1f%%" % (100 * mc["p_target"]))
    L.append("  ถึง SL ก่อน : %5.1f%%" % (100 * mc["p_stop"]))
    L.append("  ยังไม่ถึงทั้งคู่เมื่อหมดเวลา : %5.1f%%" % (100 * mc["p_open"]))
    L.append("  R เฉลี่ย %+.3f   (เปอร์เซนไทล์ R  5/25/50/75/95: %s)" % (
        mc["avg_R"], " / ".join("%+.2f" % mc["R_percentiles"][k] for k in ("5", "25", "50", "75", "95"))))
    L.append("  แท่งที่ชนทั้ง SL และ TP (นับเป็น SL): %d" % mc["ambiguous"])
    L.append("  อัตราชนะที่คุ้มทุนที่ RR นี้ = %.1f%%" % (100 * doc["break_even_win_rate"]))
    L.append("")
    L.append("ประวัติจริง (เข้าเวลาเดียวกันทุกวัน SL/TP เป็น %% ระยะเท่าแผน): %d วัน" % h["days"])
    if h["days"]:
        L.append("  TP ก่อน %d  |  SL ก่อน %d  |  ยังเปิด %d  |  R เฉลี่ย %+.3f  |  แท่งกำกวม %d"
                 % (h["target_first"], h["stop_first"], h["open"], h["avg_R"], h["ambiguous"]))
        L.append("  10 วันล่าสุด: " + ", ".join("%s %s %+.2fR" % (x["date"], x["outcome"].upper(), x["R"])
                                                  for x in h["last10"]))
    else:
        L.append("  ไม่มีวันที่มีแท่งปิดตรงเวลานี้ในช่วง lookback")
    if h["excluded_incomplete"]:
        L.append("  ตัดออก %d วัน เพราะช่วง horizon ยาวเกินเวลาเข้า (ข้อมูลไม่ครบ)" % h["excluded_incomplete"])
    L.append("")
    L.append("สรุป: " + doc["verdict"])
    L.append("คำเตือน: " + doc["warning"])
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="goldtm", description="Gold time machine (XAUUSD replay)")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="replay a plan against recent bars")
    r.add_argument("--data", help="MT5 CSV (.csv or .csv.gz); or env GOLDTM_DATA")
    r.add_argument("--side", required=True, choices=["buy", "sell"])
    r.add_argument("--entry", type=float, required=True)
    r.add_argument("--stop", type=float, required=True)
    g = r.add_mutually_exclusive_group()
    g.add_argument("--target", type=float)
    g.add_argument("--rr", type=float)
    r.add_argument("--at", required=True, help='entry time "YYYY-MM-DD HH:MM"')
    r.add_argument("--tz", default="UTC", help="timezone of --at (default UTC)")
    r.add_argument("--horizon", default="24h")
    r.add_argument("--lookback", type=float, default=120, help="days")
    r.add_argument("--replays", type=int, default=10000)
    r.add_argument("--seed", type=int, default=19)
    r.add_argument("--window", type=int, default=2)
    r.add_argument("--point", type=float, default=0.001)
    r.add_argument("--spread", type=float, help="spread in price units (overrides data)")
    r.add_argument("--json", action="store_true")
    r.add_argument("--write", nargs="?", const=DEFAULT_WRITE, metavar="PATH")
    args = ap.parse_args(argv)
    if args.cmd != "run":
        ap.print_help()
        return 2
    try:
        doc = run(args)
        if args.write:
            d = os.path.dirname(args.write)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(args.write, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=True)
                fh.write("\n")
    except GoldError as e:
        print("ข้อผิดพลาด: %s" % e, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render(doc, args.tz))
    return 0


if __name__ == "__main__":
    sys.exit(main())
