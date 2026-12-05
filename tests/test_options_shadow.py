from datetime import date, datetime, time, timezone
from types import SimpleNamespace as NS

from bot import options_shadow as os_


def test_parse_occ():
    c = os_.parse_occ("TSLA261205P00380000")
    assert c.expiry == date(2026, 12, 5) and c.side == "put" and c.strike == 380.0


def test_signal_against_market():
    assert os_.signal(-0.02, 0.01) == "put"
    assert os_.signal(0.015, -0.006) == "call"
    assert os_.signal(-0.005, 0.02) is None      # market move too small
    assert os_.signal(-0.02, -0.01) is None      # stock moving with market


def test_pick_nearest_expiry_then_atm():
    q = {"TSLA261205P00380000": (3.0, 3.3), "TSLA261205P00370000": (1.0, 1.2),
         "TSLA261212P00380000": (6.0, 6.5), "TSLA261205C00380000": (2.0, 2.2)}
    c, bid, ask = os_.pick_contract(q, "put", 381.0, date(2026, 12, 5))
    assert c.symbol == "TSLA261205P00380000" and ask == 3.3


def test_exit_rules():
    assert os_.exit_reason(3.0, 4.6, time(11)) .startswith("take-profit")
    assert os_.exit_reason(3.0, 1.7, time(11)).startswith("stop-loss")
    assert os_.exit_reason(3.0, 3.1, time(15, 45)) == "end of day"
    assert os_.exit_reason(3.0, 3.1, time(11)) is None


def test_report_math():
    rows = [{"kind": "open", "cost_usd": 300.0, "pct_of_account": 60.0},
            {"kind": "open", "cost_usd": 100.0, "pct_of_account": 20.0},
            {"kind": "close", "pnl_usd": 342.0}, {"kind": "close", "pnl_usd": -40.0}]
    r = os_.report(rows)
    assert r["total_pnl_usd"] == 302.0 and r["win_rate"] == 0.5 and r["max_cost_pct_of_500"] == 60.0


class FakeStock:
    def get_stock_snapshot(self, req):
        mk = lambda prev, last: NS(previous_daily_bar=NS(close=prev), latest_trade=NS(price=last))
        return {"QQQ": mk(100, 98), "TSLA": mk(375, 379), "AAPL": mk(200, 196)}


class FakeOpt:
    def __init__(self, bid):
        self.bid = bid

    def get_option_chain(self, req):
        q = lambda b, a: NS(latest_quote=NS(bid_price=b, ask_price=a))
        return {"TSLA261205P00380000": q(3.0, 3.3), "TSLA261205P00375000": q(1.5, 1.7)}

    def get_option_snapshot(self, req):
        return {"TSLA261205P00380000": NS(latest_quote=NS(bid_price=self.bid, ask_price=self.bid + .2))}


def test_run_opens_then_closes_without_orders(tmp_path):
    t1 = datetime(2026, 12, 5, 16, 0, tzinfo=timezone.utc)   # 11:00 ET
    ev = os_.run(tmp_path, t1, FakeStock(), FakeOpt(3.0), ["TSLA", "AAPL"])
    assert [e["underlying"] for e in ev] == ["TSLA"] and ev[0]["cost_usd"] == 330.0
    assert ev[0]["pct_of_account"] == 66.0 and ev[0]["fits_500_account"] is False
    t2 = datetime(2026, 12, 5, 17, 0, tzinfo=timezone.utc)   # 12:00 ET, bid doubled
    ev2 = os_.run(tmp_path, t2, FakeStock(), FakeOpt(6.65), ["TSLA", "AAPL"])
    close = [e for e in ev2 if e["kind"] == "close"][0]
    assert close["pnl_usd"] == 335.0 and close["reason"].startswith("take-profit")
    assert os_.report(os_._read_rows(tmp_path / os_.LOG_NAME))["closed"] == 1
