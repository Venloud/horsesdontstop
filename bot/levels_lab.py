"""Levels lab: support/resistance day trading that improves its own rules
(owner 2026-12-05: "study the important lines ... resistance, support" and
"it needs to improve as well").

The bot cannot look at a chart, so it computes the lines traders draw:
  pd     yesterday's high (resistance) and low (support)
  or15   high/low of the first 15 minutes (opening range)
  or30   high/low of the first 30 minutes
  swing5 highest high / lowest low of the last 5 days
  round  the round numbers just above and below the open
and two setups on 5-minute bars:
  breakout  a bar closes through the line -> trade in that direction
  bounce    a bar touches the line and closes back on the right side
Entry is the next bar's open, the stop is a % from entry, the target is a
multiple of the stop distance (or the 15:55 close), costs 0.02% per side.
One trade per symbol, variant and day.

`improve` replays every variant over the 5-minute history (5 ETFs since
2021), ranks on the older two thirds of the days, checks on the newest third
and names a champion only if it made money in both, beat zero after costs and
had enough trades. Each night the grid grows around the best variants.
Research only: nothing here sends orders.
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import pickle
import sys
from datetime import datetime, time as dtime, timezone
from pathlib import Path

import numpy as np

RUNTIME = Path(os.environ.get("LOCALAPPDATA", ".")) / "horsesdontstop"
DATA_NAME = "intraday-5m.pkl"
LAB_NAME = "levels-lab.json"
REPORT_NAME = "levels-lab-report.md"

OPEN, LAST_BAR, EXIT_BAR = dtime(9, 30), dtime(15, 55), dtime(15, 55)
COST = 0.0002          # per side
MIN_TRADES = 100
TEST_FRACTION = 1 / 3
TARGET_PER_YEAR = 8.0  # owner target: beat ~2x a savings rate (AGENTS.md)
MIN_PROFIT_FACTOR = 1.3
NEIGHBOUR_SHARE = 0.6  # share of nearby settings that must also make money
REFRESH_NAME = "levels-5m.pkl"   # the lab's own copy of the 5-minute bars, refreshed nightly

GRID = {"level": ["pd", "or15", "or30", "swing5", "round"],
        "setup": ["breakout", "bounce"],
        "side": ["long", "short"],
        "stop": [0.0025, 0.005, 0.01],
        "target": [1.0, 2.0, 3.0, None],   # multiple of the stop distance; None = hold to 15:55
        "until": ["11:30", "14:00"]}


# ---------------- data ----------------

def sessions(bars) -> list[tuple[str, np.ndarray, list]]:
    """Regular-session days: (day, array[n,4] o/h/l/c, times)."""
    out, cur, day = [], [], None
    for dt, o, h, lo, c in bars:
        t = dt.time()
        if not (OPEN <= t <= LAST_BAR):
            continue
        d = dt.date().isoformat()
        if d != day:
            if cur:
                out.append((day, np.array([x[1:] for x in cur], float), [x[0] for x in cur]))
            cur, day = [], d
        cur.append((t, o, h, lo, c))
    if cur:
        out.append((day, np.array([x[1:] for x in cur], float), [x[0] for x in cur]))
    return [s for s in out if len(s[2]) >= 60]     # skip half days and gaps


def round_step(price: float) -> float:
    return 10 ** (math.floor(math.log10(price)) - 1)


def levels(kind: str, days: list, i: int) -> tuple[float, float, int] | None:
    """(resistance, support, first bar index allowed to trigger) for day i."""
    _, b, times = days[i]
    if kind == "pd":
        if i == 0:
            return None
        pb = days[i - 1][1]
        return pb[:, 1].max(), pb[:, 2].min(), 1
    if kind in ("or15", "or30"):
        n = 3 if kind == "or15" else 6
        return b[:n, 1].max(), b[:n, 2].min(), n
    if kind == "swing5":
        if i < 5:
            return None
        prev = np.vstack([d[1] for d in days[i - 5:i]])
        return prev[:, 1].max(), prev[:, 2].min(), 1
    if kind == "round":
        o = b[0, 0]
        step = round_step(o)
        return math.ceil(o / step) * step + (step if o % step == 0 else 0), math.floor(o / step) * step, 1
    raise ValueError(kind)


def trigger(b: np.ndarray, res: float, sup: float, start: int, end: int, setup: str, side: str) -> int | None:
    """Index of the bar whose close triggers the setup (entry is the next bar)."""
    o, h, lo, c = b[:, 0], b[:, 1], b[:, 2], b[:, 3]
    for k in range(max(start, 1), min(end, len(c) - 1)):
        if setup == "breakout":
            if side == "long" and c[k] > res and c[k - 1] <= res:
                return k
            if side == "short" and c[k] < sup and c[k - 1] >= sup:
                return k
        else:
            if side == "long" and lo[k] <= sup and c[k] > sup and c[k - 1] > sup:
                return k
            if side == "short" and h[k] >= res and c[k] < res and c[k - 1] < res:
                return k
    return None


def exit_return(b: np.ndarray, entry_i: int, side: str, stop: float, target: float | None) -> float:
    """Net return of one trade (stop checked before target inside a bar)."""
    entry = b[entry_i, 0]
    h, lo = b[entry_i:, 1], b[entry_i:, 2]
    if side == "long":
        stop_px, tgt_px = entry * (1 - stop), (entry * (1 + stop * target) if target else None)
        hit_s = np.flatnonzero(lo <= stop_px)
        hit_t = np.flatnonzero(h >= tgt_px) if tgt_px else np.array([], int)
    else:
        stop_px, tgt_px = entry * (1 + stop), (entry * (1 - stop * target) if target else None)
        hit_s = np.flatnonzero(h >= stop_px)
        hit_t = np.flatnonzero(lo <= tgt_px) if tgt_px else np.array([], int)
    s = hit_s[0] if hit_s.size else None
    t = hit_t[0] if hit_t.size else None
    if s is not None and (t is None or s <= t):
        px = stop_px
    elif t is not None:
        px = tgt_px
    else:
        px = b[-1, 3]
    gross = px / entry - 1 if side == "long" else entry / px - 1
    return gross - 2 * COST


# ---------------- replay and improve ----------------

def vid(v: dict) -> str:
    return "{level}|{setup}|{side}|stop{stop}|tgt{target}|until{until}".format(**v)


def _bar_index(times, hhmm: str) -> int:
    lim = dtime(*map(int, hhmm.split(":")))
    return sum(1 for t in times if t <= lim)


def replay(data: dict[str, list], v: dict, cache: dict | None = None) -> list[tuple[str, float]]:
    """(day, net return) for every trade variant v makes across all symbols."""
    trades = []
    for sym, days in data.items():
        for i, (day, b, times) in enumerate(days):
            key = (sym, i, v["level"], v["setup"], v["side"], v["until"])
            if cache is not None and key in cache:
                k = cache[key]
            else:
                lv = levels(v["level"], days, i)
                k = None if lv is None else trigger(b, lv[0], lv[1], lv[2], _bar_index(times, v["until"]),
                                                     v["setup"], v["side"])
                if cache is not None:
                    cache[key] = k
            if k is not None:
                trades.append((day, exit_return(b, k + 1, v["side"], v["stop"], v["target"])))
    return trades


def score(trades: list[tuple[str, float]]) -> dict:
    if not trades:
        return {"trades": 0, "avg_pct": 0.0, "profit_factor": None, "win_rate": None, "total_pct": 0.0,
                "per_year_pct": 0.0}
    r = np.array([t[1] for t in trades])
    first, last = min(t[0] for t in trades), max(t[0] for t in trades)
    years = max((datetime.fromisoformat(last) - datetime.fromisoformat(first)).days / 365.25, 0.25)
    total = float(np.prod(1 + r) - 1)
    loss = -r[r < 0].sum()
    return {"trades": len(r), "avg_pct": round(float(r.mean()) * 100, 3),
            "profit_factor": (round(float(r[r > 0].sum() / loss), 2) if loss > 0
                              else (99.0 if (r > 0).any() else None)),
            "win_rate": round(float((r > 0).mean()), 3), "total_pct": round(total * 100, 1),
            "per_year_pct": round(((1 + total) ** (1 / years) - 1) * 100, 1) if total > -1 else -100.0}


def _hhmm_shift(hhmm: str, minutes: int) -> str | None:
    h, m = map(int, hhmm.split(":"))
    t = h * 60 + m + minutes
    return f"{t // 60:02d}:{t % 60:02d}" if 10 * 60 <= t <= 15 * 60 + 30 else None


def neighbours(v: dict) -> list[dict]:
    """Mutations of a good variant: other levels/setups, and numeric steps that
    can go between and beyond the base grid, so the search keeps moving."""
    out = []
    for k in ("level", "setup", "side"):
        out += [{**v, k: x} for x in GRID[k] if x != v[k]]
    for f in (0.8, 1.25):
        out.append({**v, "stop": round(v["stop"] * f, 5)})
        if v["target"] is not None:
            out.append({**v, "target": round(v["target"] * f, 3)})
    out.append({**v, "target": None if v["target"] is not None else 2.0})
    for m in (-30, 30):
        u = _hhmm_shift(v["until"], m)
        if u:
            out.append({**v, "until": u})
    return out


def nearby(v: dict) -> list[dict]:
    """Same rule with slightly different numbers (for the robustness gate)."""
    out = [{**v, "stop": round(v["stop"] * f, 5)} for f in (0.8, 1.25)]
    if v["target"] is not None:
        out += [{**v, "target": round(v["target"] * f, 3)} for f in (0.8, 1.25)]
    out += [{**v, "until": u} for u in (_hhmm_shift(v["until"], -30), _hhmm_shift(v["until"], 30)) if u]
    return out


def robust(b: dict, by_id: dict, data: dict, cache: dict) -> bool:
    """Most nearby settings must also make money, so one lucky setting is not trusted."""
    ok = n = 0
    for v in nearby(b["variant"]):
        e = by_id.get(vid(v))
        avg = e["all"]["avg_pct"] if e else score(replay(data, v, cache))["avg_pct"]
        n += 1
        ok += avg > 0
    return n > 0 and ok / n >= NEIGHBOUR_SHARE


def passes(b: dict) -> bool:
    pf = b["all"].get("profit_factor")
    return (b["all"]["trades"] >= MIN_TRADES and b["train"]["avg_pct"] > 0
            and b["test"]["trades"] >= MIN_TRADES // 3
            and b["test"]["per_year_pct"] >= TARGET_PER_YEAR and b["train"]["per_year_pct"] >= TARGET_PER_YEAR
            and pf is not None and pf >= MIN_PROFIT_FACTOR)


def improve(data: dict[str, list], lab: dict) -> dict:
    all_days = sorted({d for days in data.values() for d, _, _ in days})
    cut = all_days[int(len(all_days) * (1 - TEST_FRACTION))] if len(all_days) >= 3 else None
    variants = {vid(v): v for v in (dict(zip(GRID, c)) for c in itertools.product(*GRID.values()))}
    base = len(variants)
    seeds = [b["variant"] for b in lab.get("top", [])] + list(lab.get("explored", {}).values())
    for v in seeds:
        for n in [v] + neighbours(v):
            variants.setdefault(vid(n), n)
    cache, board = {}, []
    for key, v in variants.items():
        t = replay(data, v, cache)
        train = [x for x in t if cut is None or x[0] < cut]
        test = [x for x in t if cut is not None and x[0] >= cut]
        board.append({"id": key, "variant": v, "all": score(t), "train": score(train), "test": score(test)})
    board.sort(key=lambda b: (b["train"]["avg_pct"], b["train"]["trades"]), reverse=True)
    by_id = {b["id"]: b for b in board}
    champ = next((b for b in board if passes(b) and robust(b, by_id, data, cache)), None)
    return {"updated": datetime.now(timezone.utc).isoformat(), "symbols": sorted(data),
            "days": len(all_days), "check_from": cut, "variants_tested": len(board),
            "champion": champ, "top": board[:15], "new_variants": len(variants) - base,
            "generation": int(lab.get("generation", 0)) + 1,
            # keep the best non-grid variants so tomorrow's search starts from them
            "explored": {b["id"]: b["variant"] for b in board[:200]
                         if vid(b["variant"]) not in {vid(dict(zip(GRID, c)))
                                                      for c in itertools.product(*GRID.values())}}
                        | {b["id"]: b["variant"] for b in board[:15]},
            "history": (lab.get("history") or [])[-60:]
                       + [{"day": datetime.now(timezone.utc).date().isoformat(),
                           "champion": champ["id"] if champ else None}]}


def render(lab: dict) -> str:
    c = lab.get("champion")
    head = (f"`{c['id']}`: {c['all']['trades']} trades, avg {c['all']['avg_pct']}%/trade, "
            f"win {c['all']['win_rate']}, ~{c['all']['per_year_pct']}%/yr; check period avg "
            f"{c['test']['avg_pct']}% over {c['test']['trades']} trades"
            if c else f"none: no variant made {TARGET_PER_YEAR:.0f}%+/yr after costs in both periods with "
                      f"enough trades, profit factor {MIN_PROFIT_FACTOR}+ and nearby settings also profitable")
    lines = [f"# Levels lab (support/resistance) {lab.get('updated', '')[:10]}", "",
             f"{', '.join(lab.get('symbols', []))}; {lab.get('days')} days; {lab.get('variants_tested')} "
             f"variants (night {lab.get('generation')}: {lab.get('new_variants')} beyond the base grid); "
             f"check period from {lab.get('check_from')}. Costs 0.02%/side. Research only.", "",
             f"**Champion:** {head}", "",
             "| Variant | trades | avg %/trade | win | ~%/yr | check avg % | check trades |",
             "|---|---|---|---|---|---|---|"]
    for b in lab.get("top", []):
        a, t = b["all"], b["test"]
        lines.append(f"| `{b['id']}` | {a['trades']} | {a['avg_pct']} | {a['win_rate']} | "
                     f"{a['per_year_pct']} | {t['avg_pct']} | {t['trades']} |")
    return "\n".join(lines) + "\n"


def load_raw(folder: Path) -> dict[str, list]:
    own = folder / REFRESH_NAME
    return pickle.load(open(own if own.exists() else folder / DATA_NAME, "rb"))


def load(folder: Path) -> dict[str, list]:
    return {s: sessions(bars) for s, bars in load_raw(folder).items()}


def refresh(folder: Path, client, now: datetime) -> dict[str, int]:
    """Append new 5-minute bars from Alpaca to the lab's own copy (the original
    intraday-5m.pkl is never changed). Returns bars added per symbol."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    from alpaca.data.enums import DataFeed
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
    ny = ZoneInfo("America/New_York")
    raw = load_raw(folder)
    start = min(bars[-1][0] for bars in raw.values()) + timedelta(minutes=5)
    end = now - timedelta(minutes=20)
    if end <= start:
        return {}
    req = dict(symbol_or_symbols=sorted(raw), timeframe=TimeFrame(5, TimeFrameUnit.Minute), start=start, end=end)
    try:
        got = client.get_stock_bars(StockBarsRequest(**req, feed=DataFeed.SIP)).data
    except Exception:                       # plan without SIP history: fall back to IEX
        got = client.get_stock_bars(StockBarsRequest(**req, feed=DataFeed.IEX)).data
    added = {}
    for sym, bars in got.items():
        last = raw[sym][-1][0]
        new = [(b.timestamp.astimezone(ny), float(b.open), float(b.high), float(b.low), float(b.close))
               for b in bars if b.timestamp.astimezone(ny) > last]
        raw[sym].extend(new)
        added[sym] = len(new)
    tmp = (folder / REFRESH_NAME).with_suffix(".tmp")
    with open(tmp, "wb") as f:
        pickle.dump(raw, f)
    os.replace(tmp, folder / REFRESH_NAME)
    return added


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--folder", type=Path, default=RUNTIME)
    ap.add_argument("--refresh", action="store_true", help="fetch new 5-minute bars from Alpaca first")
    a = ap.parse_args(argv)
    if a.refresh:
        from alpaca.data.historical import StockHistoricalDataClient
        client = StockHistoricalDataClient(os.environ["ALPACA_PAPER_API_KEY"], os.environ["ALPACA_PAPER_SECRET_KEY"])
        print("refresh:", refresh(a.folder, client, datetime.now(timezone.utc)))
    lab_path = a.folder / LAB_NAME
    old = json.loads(lab_path.read_text(encoding="utf-8")) if lab_path.exists() else {}
    lab = improve(load(a.folder), old)
    tmp = lab_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(lab, indent=1, default=str), encoding="utf-8")
    os.replace(tmp, lab_path)
    report = render(lab)
    (a.folder / REPORT_NAME).write_text(report, encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
