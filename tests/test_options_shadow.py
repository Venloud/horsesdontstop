from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace as NS

from bot import options_shadow as o


def test_parse_occ():
    c = o.parse_occ("TSLA261205P00380000")
    assert c.expiry == date(2026, 12, 5) and c.side == "put" and c.strike == 380.0


def test_signal_against_market():
    assert o.signal(-0.02, 0.01) == "put"
    assert o.signal(0.015, -0.006) == "call"
    assert o.signal(-0.005, 0.02) is None
    assert o.signal(-0.02, -0.01) is None
    assert o.signal(-0.012, 0.004, market_move=0.015) is None


def test_pick_near_and_week():
    q = {"TSLA261205P00380000": (3.0, 3.3), "TSLA261205P00370000": (1.0, 1.2),
         "TSLA261212P00380000": (6.0, 6.5), "TSLA261205C00380000": (2.0, 2.2)}
    near = o.pick_contract(q, "put", 381.0, date(2026, 12, 5))
    week = o.pick_contract(q, "put", 381.0, date(2026, 12, 5), min_days=5)
    assert near[0].symbol == "TSLA261205P00380000" and week[0].symbol == "TSLA261212P00380000"


def _open(day, contract, ask, mkt=-2.0, stk=1.0, kind="near"):
    return {"kind": "open", "day": day, "contract": contract, "ask": ask, "cost_usd": ask * 100,
            "market_chg_pct": mkt, "stock_chg_pct": stk, "expiry_kind": kind, "underlying": contract[:4],
            "pct_of_account": ask / 5}


def _marks(contract, bids):
    return [{"kind": "mark", "contract": contract, "bid": b} for b in bids]


def test_replay_exits():
    rows = [_open("2026-12-07", "AAAA1", 2.0)] + _marks("AAAA1", [1.9, 2.4, 3.2, 1.0])
    base = {"market_move": 0.01, "against": 0.005, "expiry": "near", "per_day": 3}
    assert o.replay(rows, {**base, "take_profit": 0.5, "stop_loss": -0.4})[0]["pnl_usd"] == 120.0
    assert o.replay(rows, {**base, "take_profit": None, "stop_loss": None})[0]["pnl_usd"] == -100.0
    assert o.replay(rows, {**base, "market_move": 0.03, "take_profit": None, "stop_loss": None}) == []


def test_improve_picks_rule_that_wins_in_both_periods():
    rows, d0 = [], date(2026, 12, 7)
    for i in range(30):
        day = (d0 + timedelta(days=i)).isoformat()
        big, small = f"BIG{i:03d}", f"SML{i:03d}"
        rows += [_open(day, small, 2.0, mkt=-0.8), _open(day, big, 2.0, mkt=-2.5)]
        rows += _marks(big, [2.2, 3.4, 2.0]) + _marks(small, [1.5, 1.0, 0.5])
    lab = o.improve(rows, {})
    c = lab["champion"]
    assert c and c["variant"]["market_move"] >= 0.01 and c["all"]["pnl_usd"] > 0
    assert c["variant"]["take_profit"] is not None
    lab2 = o.improve(rows, lab)          # neighbours of last night's best get added
    assert lab2["variants_tested"] >= lab["variants_tested"]
    assert "Champion" in o.render(lab2)


def test_improve_no_champion_without_enough_trades():
    rows = [_open("2026-12-07", "AAAA1", 2.0)] + _marks("AAAA1", [4.0])
    assert o.improve(rows, {})["champion"] is None


class FakeStock:
    def get_stock_snapshot(self, req):
        mk = lambda prev, last: NS(previous_daily_bar=NS(close=prev), latest_trade=NS(price=last))
        return {"QQQ": mk(100, 98), "TSLA": mk(375, 379), "AAPL": mk(200, 196)}


class FakeOpt:
    def __init__(self, bid):
        self.bid = bid

    def get_option_chain(self, req):
        q = lambda b, a: NS(latest_quote=NS(bid_price=b, ask_price=a))
        return {"TSLA261207P00380000": q(3.0, 3.3), "TSLA261214P00380000": q(6.0, 6.4)}

    def get_option_snapshot(self, req):
        return {s: NS(latest_quote=NS(bid_price=self.bid, ask_price=self.bid + .2)) for s in req.symbol_or_symbols}


def test_run_records_paths_and_improves_without_orders(tmp_path):
    u = ["TSLA", "AAPL"]
    ev = o.run(tmp_path, datetime(2026, 12, 7, 16, 0, tzinfo=timezone.utc), FakeStock(), FakeOpt(3.0), u)
    assert sorted(e["expiry_kind"] for e in ev) == ["near", "week"]
    assert ev[0]["cost_usd"] == 330.0 and ev[0]["pct_of_account"] == 66.0
    o.run(tmp_path, datetime(2026, 12, 7, 17, 0, tzinfo=timezone.utc), FakeStock(), FakeOpt(5.0), u)
    o.run(tmp_path, datetime(2026, 12, 7, 20, 55, tzinfo=timezone.utc), FakeStock(), FakeOpt(4.0), u)  # 15:55 ET
    rows = o._read_rows(tmp_path / o.LOG_NAME)
    assert len([r for r in rows if r["kind"] == "mark"]) == 6
    assert (tmp_path / o.LAB_NAME).exists() and (tmp_path / o.REPORT_NAME).exists()
    assert o._read_rows(tmp_path / o.LOG_NAME) and not any(r["kind"] == "order" for r in rows)


def test_search_moves_beyond_the_grid():
    v = {"market_move": 0.01, "against": 0.005, "take_profit": 0.5, "stop_loss": -0.4, "expiry": "near",
         "per_day": 1}
    ns = o.neighbours(v)
    assert any(n["market_move"] not in o.GRID["market_move"] for n in ns)
    assert any(n["per_day"] == 2 for n in ns)


def test_lucky_single_setting_is_not_champion():
    # only an exact take-profit of 0.25 wins; every nearby setting loses
    rows, d0 = [], date(2026, 12, 7)
    for i in range(30):
        day, c = (d0 + timedelta(days=i)).isoformat(), f"LKY{i:03d}"
        rows += [_open(day, c, 2.0, mkt=-2.5)] + _marks(c, [2.5, 0.2])
    lab = o.improve(rows, {})
    c = lab["champion"]
    assert c is None or o.robust(c, [r for r in rows if r["kind"] == "open"], o._paths(rows))
