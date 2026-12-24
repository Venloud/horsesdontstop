from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np

from bot import levels_lab as L

NY = ZoneInfo("America/New_York")


def _day(d0, prices, wiggle=0.1):
    t = datetime(d0.year, d0.month, d0.day, 9, 30, tzinfo=NY)
    return [(t + timedelta(minutes=5 * i), p, p + wiggle, p - wiggle, p) for i, p in enumerate(prices)]


def test_sessions_keep_regular_hours():
    d = datetime(2026, 1, 5)
    bars = [(datetime(2026, 1, 5, 8, 0, tzinfo=NY), 1, 1, 1, 1)] + _day(d, [100] * 78)
    s = L.sessions(bars)
    assert len(s) == 1 and s[0][1].shape == (78, 4)


def test_breakout_and_exit():
    b = np.array([[100, 100.1, 99.9, 100]] * 5 + [[100, 101.2, 100, 101.1]] + [[101.2, 104, 101, 103]] * 10)
    k = L.trigger(b, 101.0, 99.0, 1, 15, "breakout", "long")
    assert k == 5
    r = L.exit_return(b, k + 1, "long", 0.005, 2.0)   # target +1% from 101.2 hit
    assert abs(r - (0.01 - 2 * L.COST)) < 1e-9


def test_stop_before_target_in_same_bar():
    b = np.array([[100, 103, 98, 100]])
    assert L.exit_return(b, 0, "long", 0.01, 1.0) < 0


def test_round_levels():
    res, sup, _ = L.levels("round", [("d", np.array([[587.6, 588, 587, 587.8]] * 60), [])], 0)
    assert (res, sup) == (590, 580)


def test_improve_finds_planted_edge():
    # every day: price breaks above yesterday's high at bar 10 and runs up
    data, d0 = {"XYZ": []}, datetime(2024, 1, 2)
    bars = []
    for i in range(300):
        base = 100 + i * 0.01
        p = [base] * 10 + [base + 0.5 + 0.1 * j for j in range(68)]
        bars += _day(d0 + timedelta(days=i), p, wiggle=0.05)
    data["XYZ"] = L.sessions(bars)
    lab = L.improve(data, {})
    c = lab["champion"]
    assert c and c["variant"]["side"] == "long" and c["test"]["avg_pct"] > 0
    assert "Champion" in L.render(lab)


def test_refresh_appends_to_own_copy_only(tmp_path):
    import pickle
    from datetime import timezone
    from types import SimpleNamespace as NS
    t0 = datetime(2026, 11, 30, 15, 55, tzinfo=NY)
    pickle.dump({"SPY": [(t0, 1, 1, 1, 1)]}, open(tmp_path / L.DATA_NAME, "wb"))

    class Client:
        def get_stock_bars(self, req):
            ts = [t0, t0 + timedelta(days=1, minutes=-385), t0 + timedelta(days=1, minutes=-380)]
            return NS(data={"SPY": [NS(timestamp=t.astimezone(timezone.utc), open=2, high=2, low=2, close=2)
                                    for t in ts]})

    added = L.refresh(tmp_path, Client(), datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc))
    assert added == {"SPY": 2}
    assert len(pickle.load(open(tmp_path / L.REFRESH_NAME, "rb"))["SPY"]) == 3
    assert len(pickle.load(open(tmp_path / L.DATA_NAME, "rb"))["SPY"]) == 1


def test_search_moves_beyond_the_grid():
    v = {"level": "pd", "setup": "breakout", "side": "long", "stop": 0.005, "target": 2.0, "until": "11:30"}
    ns = L.neighbours(v)
    assert any(n["stop"] not in L.GRID["stop"] for n in ns)
    assert any(n["until"] == "12:00" for n in ns)
