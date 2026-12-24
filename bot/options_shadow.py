"""Options shadow lab: log options trades it would make, never place them, and
improve its own rules from the results (owner 2026-12-05).

Idea (from a TikTok Venloud sent): when the market (QQQ) makes a big intraday
move and a stock goes the other way, bet that the stock catches up the same
day: buy a put if the market is falling, a call if it is rising.

NEVER sends orders (data clients only). Every 5 minutes it:
  1. records the live bid of every tracked contract (its price path), and
  2. logs new signals with two candidate contracts each (nearest expiry and
     about a week out, strike closest to the stock), using loose thresholds.
After 15:50 ET it runs `improve`: it replays the recorded paths under many
rule variants (entry thresholds, take-profit, stop-loss, expiry, trades per
day), scores them on older days and checks them on the newest days, and names
a champion only when it has enough trades and wins on both. The variant grid
grows around the best variants each night, so the rules keep improving as
data comes in. `--report` prints the champion and the leaderboard.
Quotes come from Alpaca's free "indicative" feed: entry at the ask, exit at
the bid, approximate.
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
RUNTIME = Path(os.environ.get("LOCALAPPDATA", ".")) / "horsesdontstop"
LOG_NAME = "options-shadow.jsonl"
STATE_NAME = "options-shadow-state.json"
LAB_NAME = "options-shadow-lab.json"
REPORT_NAME = "options-shadow-report.md"

MARKET = "QQQ"
LOG_MARKET_MOVE = 0.0075   # loosest thresholds logged; variants filter tighter
LOG_AGAINST_MOVE = 0.0025
ENTRY_START, ENTRY_END = dtime(10, 0), dtime(14, 30)
TRACK_UNTIL = dtime(15, 45)
IMPROVE_AFTER = dtime(15, 50)
MAX_SIGNALS_PER_DAY = 8
WEEK_MIN_DAYS, MAX_EXPIRY_DAYS = 5, 12
ACCOUNT_USD = 500.0        # Venloud's planned real starting money, for "% of account"
MIN_TRADES = 20            # champion needs at least this many trades in total
TEST_FRACTION = 1 / 3      # newest third of the days is the check period
MIN_PROFIT_FACTOR = 1.3
NEIGHBOUR_SHARE = 0.6      # share of nearby settings that must also make money

OCC = re.compile(r"^(?P<root>[A-Z.]+)(?P<ymd>\d{6})(?P<cp>[CP])(?P<strike>\d{8})$")

GRID = {"market_move": [0.0075, 0.01, 0.015, 0.02],
        "against": [0.0025, 0.005, 0.01],
        "take_profit": [0.25, 0.5, 1.0, None],
        "stop_loss": [-0.25, -0.4, -0.6, None],
        "expiry": ["near", "week"],
        "per_day": [1, 3]}


@dataclass(frozen=True)
class Contract:
    symbol: str
    expiry: date
    side: str          # "call" | "put"
    strike: float


def parse_occ(symbol: str) -> Contract | None:
    m = OCC.match(symbol)
    if not m:
        return None
    y, mo, d = int(m["ymd"][:2]), int(m["ymd"][2:4]), int(m["ymd"][4:])
    return Contract(symbol, date(2000 + y, mo, d), "call" if m["cp"] == "C" else "put",
                    int(m["strike"]) / 1000)


def signal(market_chg: float, stock_chg: float, market_move: float = LOG_MARKET_MOVE,
           against: float = LOG_AGAINST_MOVE) -> str | None:
    """put/call when the stock goes against a big market move, else None."""
    if market_chg <= -market_move and stock_chg >= against:
        return "put"
    if market_chg >= market_move and stock_chg <= -against:
        return "call"
    return None


def pick_contract(quotes: dict[str, tuple[float, float]], side: str, spot: float, today: date,
                  min_days: int = 0) -> tuple[Contract, float, float] | None:
    """Nearest expiry at least min_days out (max 12), then strike closest to spot."""
    best = None
    for sym, (bid, ask) in quotes.items():
        c = parse_occ(sym)
        if not c or c.side != side:
            continue
        if not (today + timedelta(days=min_days) <= c.expiry <= today + timedelta(days=MAX_EXPIRY_DAYS)):
            continue
        if not (ask and ask > 0 and bid is not None and bid >= 0 and ask >= bid):
            continue
        key = (c.expiry, abs(c.strike - spot))
        if best is None or key < best[0]:
            best = (key, c, bid, ask)
    return (best[1], best[2], best[3]) if best else None


# ---------------- replay and improve (pure, no network) ----------------

def vid(v: dict) -> str:
    return ("mm{market_move}|ag{against}|tp{take_profit}|sl{stop_loss}|{expiry}|{per_day}pd"
            .format(**v))


def _paths(rows: list[dict]) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    for r in rows:
        if r.get("kind") == "mark":
            out.setdefault(r["contract"], []).append(r["bid"])
    return out


def replay(rows: list[dict], v: dict, paths: dict | None = None) -> list[dict]:
    """Trades variant v would have made: entry at the ask, exit at the first
    bid that hits take-profit/stop-loss, else the last recorded bid."""
    paths = _paths(rows) if paths is None else paths
    trades, per_day = [], {}
    for r in rows:
        if r.get("kind") != "open" or r.get("expiry_kind") != v["expiry"]:
            continue
        if signal(r["market_chg_pct"] / 100, r["stock_chg_pct"] / 100, v["market_move"], v["against"]) is None:
            continue
        if per_day.get(r["day"], 0) >= v["per_day"]:
            continue
        path = paths.get(r["contract"])
        if not path:
            continue
        per_day[r["day"]] = per_day.get(r["day"], 0) + 1
        entry, exit_px = r["ask"], path[-1]
        for bid in path:
            ch = bid / entry - 1
            if v["take_profit"] is not None and ch >= v["take_profit"]:
                exit_px = bid
                break
            if v["stop_loss"] is not None and ch <= v["stop_loss"]:
                exit_px = bid
                break
        trades.append({"day": r["day"], "cost_usd": r["cost_usd"],
                       "pnl_usd": round((exit_px - entry) * 100, 2)})
    return trades


def score(trades: list[dict]) -> dict:
    pnl = sum(t["pnl_usd"] for t in trades)
    cost = sum(t["cost_usd"] for t in trades)
    wins = sum(1 for t in trades if t["pnl_usd"] > 0)
    gain = sum(t["pnl_usd"] for t in trades if t["pnl_usd"] > 0)
    loss = -sum(t["pnl_usd"] for t in trades if t["pnl_usd"] < 0)
    return {"trades": len(trades), "pnl_usd": round(pnl, 2),
            "profit_factor": round(gain / loss, 2) if loss > 0 else (None if not gain else 99.0),
            "return_on_cost": round(pnl / cost, 4) if cost else 0.0,
            "win_rate": round(wins / len(trades), 3) if trades else None}


def neighbours(v: dict) -> list[dict]:
    """Mutations of a good variant, including values between and beyond the
    base grid, so the search keeps moving as data comes in."""
    out = [{**v, "expiry": x} for x in GRID["expiry"] if x != v["expiry"]]
    for f in (0.8, 1.25):
        for k in ("market_move", "against"):
            out.append({**v, k: round(v[k] * f, 5)})
        for k in ("take_profit", "stop_loss"):
            if v[k] is not None:
                out.append({**v, k: round(v[k] * f, 3)})
    out.append({**v, "take_profit": None if v["take_profit"] is not None else 0.5})
    out.append({**v, "stop_loss": None if v["stop_loss"] is not None else -0.4})
    out += [{**v, "per_day": n} for n in (v["per_day"] - 1, v["per_day"] + 1) if 1 <= n <= 5]
    return out


def nearby(v: dict) -> list[dict]:
    """Same rule with slightly different numbers (for the robustness gate)."""
    out = []
    for f in (0.8, 1.25):
        out += [{**v, k: round(v[k] * f, 5)} for k in ("market_move", "against")]
        out += [{**v, k: round(v[k] * f, 3)} for k in ("take_profit", "stop_loss") if v[k] is not None]
    return out


def robust(b: dict, opens: list[dict], paths: dict) -> bool:
    ns = nearby(b["variant"])
    ok = sum(1 for v in ns if score(replay(opens, v, paths))["pnl_usd"] > 0)
    return bool(ns) and ok / len(ns) >= NEIGHBOUR_SHARE


def passes(b: dict) -> bool:
    pf = b["all"].get("profit_factor")
    return (b["all"]["trades"] >= MIN_TRADES and b["train"]["pnl_usd"] > 0 and b["test"]["trades"] > 0
            and b["test"]["pnl_usd"] > 0 and pf is not None and pf >= MIN_PROFIT_FACTOR)


def improve(rows: list[dict], lab: dict) -> dict:
    """Score every variant (base grid + neighbours of last night's best) on the
    older days, check on the newest days, pick a champion."""
    days = sorted({r["day"] for r in rows if r.get("kind") == "open"})
    cut = days[int(len(days) * (1 - TEST_FRACTION))] if len(days) >= 3 else None
    variants = {vid(v): v for v in (dict(zip(GRID, combo)) for combo in itertools.product(*GRID.values()))}
    base_ids = set(variants)
    seeds = [b["variant"] for b in lab.get("top", [])] + list(lab.get("explored", {}).values())
    for v in seeds:
        for n in [v] + neighbours(v):
            variants.setdefault(vid(n), n)
    paths, board = _paths(rows), []
    opens = [r for r in rows if r.get("kind") == "open"]
    for key, v in variants.items():
        t = replay(opens, v, paths)
        train = [x for x in t if cut is None or x["day"] < cut]
        test = [x for x in t if cut is not None and x["day"] >= cut]
        board.append({"id": key, "variant": v, "all": score(t), "train": score(train), "test": score(test)})
    board.sort(key=lambda b: (b["train"]["return_on_cost"], b["all"]["trades"]), reverse=True)
    champ = next((b for b in board if passes(b) and robust(b, opens, paths)), None)
    return {"updated": datetime.now(timezone.utc).isoformat(), "days": len(days), "check_from": cut,
            "variants_tested": len(board), "champion": champ, "top": board[:10],
            "new_variants": len(variants) - len(base_ids), "generation": int(lab.get("generation", 0)) + 1,
            "explored": {b["id"]: b["variant"] for b in board[:200] if b["id"] not in base_ids}
                        | {b["id"]: b["variant"] for b in board[:10]},
            "history": (lab.get("history") or [])[-60:]
                       + [{"days": len(days), "champion": champ["id"] if champ else None}]}


def render(lab: dict) -> str:
    c = lab.get("champion")
    lines = [f"# Options shadow lab ({lab.get('updated', '')[:10]})", "",
             f"Days recorded: {lab.get('days')}, variants tested: {lab.get('variants_tested')} "
             f"(night {lab.get('generation')}: {lab.get('new_variants')} beyond the base grid), "
             f"check period from: {lab.get('check_from')}.", "",
             "**Champion:** " + (f"`{c['id']}`: {c['all']['trades']} trades, ${c['all']['pnl_usd']}, "
                                 f"win {c['all']['win_rate']}, check period ${c['test']['pnl_usd']}"
                                 if c else f"none yet (needs {MIN_TRADES}+ trades, a profit in both periods, "
                                           f"profit factor {MIN_PROFIT_FACTOR}+ and nearby settings profitable)"),
             "", "| Variant | trades | P/L $ | return on cost | win | check P/L $ |", "|---|---|---|---|---|---|"]
    for b in lab.get("top", []):
        lines.append(f"| `{b['id']}` | {b['all']['trades']} | {b['all']['pnl_usd']} | "
                     f"{b['all']['return_on_cost']:.1%} | {b['all']['win_rate']} | {b['test']['pnl_usd']} |")
    return "\n".join(lines) + "\n"


def summary(rows: list[dict]) -> dict:
    opens = [r for r in rows if r.get("kind") == "open"]
    return {"signals_logged": len(opens), "days": len({r["day"] for r in opens}),
            "avg_cost_usd": round(sum(r["cost_usd"] for r in opens) / len(opens), 2) if opens else None,
            "max_cost_pct_of_500": max((r["pct_of_account"] for r in opens), default=None)}


# ---------------- live recording (Alpaca data only; no trading client) ----------------

def _read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _append(path: Path, row: dict) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, default=str) + "\n")


def _day_changes(stock_client, symbols: list[str]) -> dict[str, tuple[float, float]]:
    from alpaca.data.enums import DataFeed
    from alpaca.data.requests import StockSnapshotRequest
    snaps = stock_client.get_stock_snapshot(StockSnapshotRequest(symbol_or_symbols=symbols, feed=DataFeed.IEX))
    out = {}
    for s, sn in snaps.items():
        try:
            prev, last = float(sn.previous_daily_bar.close), float(sn.latest_trade.price)
        except (AttributeError, TypeError):
            continue
        if prev > 0:
            out[s] = (last, last / prev - 1)
    return out


def _option_quotes(option_client, underlying: str, side: str | None, spot: float, today: date,
                   symbols: list[str] | None = None) -> dict[str, tuple[float, float]]:
    from alpaca.data.enums import OptionsFeed
    from alpaca.data.requests import OptionChainRequest, OptionSnapshotRequest
    if symbols:
        snaps = option_client.get_option_snapshot(OptionSnapshotRequest(symbol_or_symbols=symbols,
                                                                        feed=OptionsFeed.INDICATIVE))
    else:
        from alpaca.trading.enums import ContractType
        snaps = option_client.get_option_chain(OptionChainRequest(
            underlying_symbol=underlying, feed=OptionsFeed.INDICATIVE,
            type=ContractType.PUT if side == "put" else ContractType.CALL,
            expiration_date_gte=today, expiration_date_lte=today + timedelta(days=MAX_EXPIRY_DAYS),
            strike_price_gte=round(spot * 0.95, 2), strike_price_lte=round(spot * 1.05, 2)))
    out = {}
    for sym, sn in (snaps or {}).items():
        q = getattr(sn, "latest_quote", None)
        if q is not None:
            out[sym] = (float(q.bid_price or 0), float(q.ask_price or 0))
    return out


def run(folder: Path, now: datetime, stock_client, option_client, universe: list[str]) -> list[dict]:
    log, state_path = folder / LOG_NAME, folder / STATE_NAME
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"open": []}
    local = now.astimezone(NY)
    today, t = local.date(), local.time()
    events = []

    # 1) record the price path of tracked contracts; stop tracking after 15:45
    if state["open"]:
        quotes = _option_quotes(option_client, "", None, 0, today, symbols=[p["contract"] for p in state["open"]])
        still = []
        for pos in state["open"]:
            q = quotes.get(pos["contract"])
            if q is not None:
                _append(log, {"kind": "mark", "at": now.isoformat(), "contract": pos["contract"], "bid": q[0]})
            if pos["day"] == today.isoformat() and t < TRACK_UNTIL:
                still.append(pos)
        state["open"] = still

    # 2) new signals, two contracts each
    opened_today = [r for r in _read_rows(log) if r.get("kind") == "open" and r["day"] == today.isoformat()]
    signals_today = {r["underlying"] for r in opened_today}
    if ENTRY_START <= t <= ENTRY_END and len(signals_today) < MAX_SIGNALS_PER_DAY:
        moves = _day_changes(stock_client, [MARKET] + [s for s in universe if s != MARKET])
        if MARKET in moves:
            mkt = moves[MARKET][1]
            cands = sorted(((abs(chg - mkt), s, spot, chg, signal(mkt, chg)) for s, (spot, chg) in moves.items()
                            if s not in (MARKET, "SPY") and s not in signals_today), reverse=True)
            for gap, s, spot, chg, side in cands:
                if side is None or len(signals_today) >= MAX_SIGNALS_PER_DAY:
                    continue
                quotes = _option_quotes(option_client, s, side, spot, today)
                for kind, min_days in (("near", 0), ("week", WEEK_MIN_DAYS)):
                    pick = pick_contract(quotes, side, spot, today, min_days)
                    if not pick:
                        continue
                    c, bid, ask = pick
                    cost = round(ask * 100, 2)
                    row = {"kind": "open", "at": now.isoformat(), "day": today.isoformat(), "underlying": s,
                           "expiry_kind": kind, "contract": c.symbol, "side": side, "strike": c.strike,
                           "expiry": c.expiry.isoformat(), "stock_price": spot,
                           "stock_chg_pct": round(chg * 100, 2), "market_chg_pct": round(mkt * 100, 2),
                           "bid": bid, "ask": ask, "cost_usd": cost,
                           "pct_of_account": round(cost / ACCOUNT_USD * 100, 1)}
                    _append(log, row)
                    _append(log, {"kind": "mark", "at": now.isoformat(), "contract": c.symbol, "bid": bid})
                    events.append(row)
                    state["open"].append({"day": row["day"], "underlying": s, "contract": c.symbol})
                signals_today.add(s)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, state_path)

    # 3) after the close of tracking: improve the rules
    if t >= IMPROVE_AFTER:
        lab_path = folder / LAB_NAME
        if not lab_path.exists() or json.loads(lab_path.read_text(encoding="utf-8")).get("updated", "")[:10] != \
                now.date().isoformat():
            write_lab(folder)
    return events


def write_lab(folder: Path) -> dict:
    lab_path = folder / LAB_NAME
    old = json.loads(lab_path.read_text(encoding="utf-8")) if lab_path.exists() else {}
    lab = improve(_read_rows(folder / LOG_NAME), old)
    tmp = lab_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(lab, indent=1, default=str), encoding="utf-8")
    os.replace(tmp, lab_path)
    (folder / REPORT_NAME).write_text(render(lab), encoding="utf-8")
    return lab


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--folder", type=Path, default=RUNTIME)
    ap.add_argument("--report", action="store_true", help="re-run improve on the log and print the report")
    a = ap.parse_args(argv)
    if a.report:
        lab = write_lab(a.folder)
        print(json.dumps(summary(_read_rows(a.folder / LOG_NAME))))
        print(render(lab))
        return 0
    now = datetime.now(timezone.utc)
    if now.astimezone(NY).weekday() >= 5:
        print("OPTIONS-SHADOW: weekend, nothing to do")
        return 0
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.historical.option import OptionHistoricalDataClient
    from .daily_market_recorder import TRADABLE
    key, secret = os.environ["ALPACA_PAPER_API_KEY"], os.environ["ALPACA_PAPER_SECRET_KEY"]
    events = run(a.folder, now, StockHistoricalDataClient(key, secret),
                 OptionHistoricalDataClient(key, secret), list(TRADABLE))
    for e in events:
        print(json.dumps(e, default=str))
    print(f"OPTIONS-SHADOW: ok new={len(events)} (log only, no orders)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
