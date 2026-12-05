"""Options shadow log: decide options trades, never place them (owner 2026-12-05).

Idea (from a TikTok Venloud sent): when the market (QQQ) makes a big intraday
move and a stock goes the other way, bet that the stock catches up the same
day: buy a put if the market is falling, a call if it is rising, nearest
expiry, strike closest to the stock price.

This module NEVER sends orders. Every run it:
  1. checks open shadow trades against live option bids and closes them on
     +50% / -40% / 15:45 ET (whichever comes first), and
  2. looks for new signals and records what it would buy and what it costs.
Everything goes to options-shadow.jsonl; `--report` sums the money it would
have made. Quotes come from Alpaca's free "indicative" options feed, so fills
are approximate (entry at the ask, exit at the bid).
"""
from __future__ import annotations

import argparse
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

MARKET = "QQQ"
MARKET_MOVE = 0.010      # QQQ at least 1% from yesterday's close
AGAINST_MOVE = 0.005     # stock at least 0.5% the other way
ENTRY_START, ENTRY_END = dtime(10, 0), dtime(14, 30)
CLOSE_BY = dtime(15, 45)
TAKE_PROFIT, STOP_LOSS = 0.50, -0.40
MAX_NEW_PER_DAY = 3
MAX_EXPIRY_DAYS = 7
ACCOUNT_USD = 500.0      # Venloud's planned real starting money, for "% of account"

OCC = re.compile(r"^(?P<root>[A-Z.]+)(?P<ymd>\d{6})(?P<cp>[CP])(?P<strike>\d{8})$")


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


def signal(market_chg: float, stock_chg: float) -> str | None:
    """put/call when the stock goes against a big market move, else None."""
    if market_chg <= -MARKET_MOVE and stock_chg >= AGAINST_MOVE:
        return "put"
    if market_chg >= MARKET_MOVE and stock_chg <= -AGAINST_MOVE:
        return "call"
    return None


def pick_contract(quotes: dict[str, tuple[float, float]], side: str, spot: float,
                  today: date) -> tuple[Contract, float, float] | None:
    """Nearest expiry (today..+7d), then strike closest to spot; needs a real bid/ask."""
    best = None
    for sym, (bid, ask) in quotes.items():
        c = parse_occ(sym)
        if not c or c.side != side or not (today <= c.expiry <= today + timedelta(days=MAX_EXPIRY_DAYS)):
            continue
        if not (ask and ask > 0 and bid is not None and bid >= 0 and ask >= bid):
            continue
        key = (c.expiry, abs(c.strike - spot))
        if best is None or key < best[0]:
            best = (key, c, bid, ask)
    return (best[1], best[2], best[3]) if best else None


def exit_reason(entry_cost: float, bid: float, now_local: dtime) -> str | None:
    change = bid / entry_cost - 1 if entry_cost else 0.0
    if change >= TAKE_PROFIT:
        return f"take-profit {TAKE_PROFIT:.0%}"
    if change <= STOP_LOSS:
        return f"stop-loss {STOP_LOSS:.0%}"
    if now_local >= CLOSE_BY:
        return "end of day"
    return None


def report(rows: list[dict]) -> dict:
    closed = [r for r in rows if r.get("kind") == "close"]
    opened = [r for r in rows if r.get("kind") == "open"]
    pnl = sum(r["pnl_usd"] for r in closed)
    wins = sum(1 for r in closed if r["pnl_usd"] > 0)
    return {"signals": len(opened), "closed": len(closed),
            "open": len(opened) - len(closed),
            "wins": wins, "win_rate": round(wins / len(closed), 3) if closed else None,
            "total_pnl_usd": round(pnl, 2),
            "avg_cost_usd": round(sum(r["cost_usd"] for r in opened) / len(opened), 2) if opened else None,
            "max_cost_pct_of_500": max((r["pct_of_account"] for r in opened), default=None)}


# ---------- I/O (Alpaca data only; no trading client is ever created) ----------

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

    # 1) manage open shadow trades
    still = []
    for pos in state["open"]:
        q = _option_quotes(option_client, "", None, 0, today, symbols=[pos["contract"]]).get(pos["contract"])
        bid = q[0] if q else None
        expired = date.fromisoformat(pos["expiry"]) < today
        why = "expired (no quote)" if expired and bid is None else (
            exit_reason(pos["cost_usd"] / 100, bid, t) if bid is not None else None)
        if pos["day"] != today.isoformat() and why is None:
            why = "end of day (missed close)"
        if why:
            exit_px = bid or 0.0
            row = {"kind": "close", "at": now.isoformat(), "contract": pos["contract"],
                   "underlying": pos["underlying"], "exit_bid": exit_px, "proceeds_usd": round(exit_px * 100, 2),
                   "cost_usd": pos["cost_usd"], "pnl_usd": round(exit_px * 100 - pos["cost_usd"], 2),
                   "pnl_pct": round((exit_px * 100 / pos["cost_usd"] - 1) * 100, 1), "reason": why}
            _append(log, row)
            events.append(row)
        else:
            still.append(pos)
    state["open"] = still

    # 2) new signals
    opened_today = [r for r in _read_rows(log) if r.get("kind") == "open" and r["day"] == today.isoformat()]
    if ENTRY_START <= t <= ENTRY_END and len(opened_today) < MAX_NEW_PER_DAY:
        held = {r["underlying"] for r in opened_today}
        moves = _day_changes(stock_client, [MARKET] + [s for s in universe if s != MARKET])
        if MARKET in moves:
            mkt = moves[MARKET][1]
            cands = []
            for s, (spot, chg) in moves.items():
                side = signal(mkt, chg) if s not in (MARKET, "SPY") and s not in held else None
                if side:
                    cands.append((abs(chg - mkt), s, spot, chg, side))
            for gap, s, spot, chg, side in sorted(cands, reverse=True):
                if len(opened_today) >= MAX_NEW_PER_DAY:
                    break
                pick = pick_contract(_option_quotes(option_client, s, side, spot, today), side, spot, today)
                if not pick:
                    continue
                c, bid, ask = pick
                cost = round(ask * 100, 2)
                row = {"kind": "open", "at": now.isoformat(), "day": today.isoformat(), "underlying": s,
                       "contract": c.symbol, "side": side, "strike": c.strike, "expiry": c.expiry.isoformat(),
                       "stock_price": spot, "stock_chg_pct": round(chg * 100, 2),
                       "market_chg_pct": round(mkt * 100, 2), "bid": bid, "ask": ask, "cost_usd": cost,
                       "pct_of_account": round(cost / ACCOUNT_USD * 100, 1),
                       "fits_500_account": cost <= ACCOUNT_USD * 0.25}
                _append(log, row)
                events.append(row)
                opened_today.append(row)
                state["open"].append({k: row[k] for k in ("day", "underlying", "contract", "expiry", "cost_usd")})
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, state_path)
    return events


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--folder", type=Path, default=RUNTIME)
    ap.add_argument("--report", action="store_true", help="sum the shadow log and exit")
    a = ap.parse_args(argv)
    if a.report:
        print(json.dumps(report(_read_rows(a.folder / LOG_NAME)), indent=1))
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
    print(f"OPTIONS-SHADOW: ok events={len(events)} (log only, no orders)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
