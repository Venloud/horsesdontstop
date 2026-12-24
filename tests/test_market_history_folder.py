from pathlib import Path

from bot import daily_market_recorder as rec


def test_default_folder_is_the_recorder_folder(monkeypatch):
    monkeypatch.delenv("HDS_MARKET_HISTORY", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", "C:/x")
    assert rec.default_folder() == Path("C:/x") / "horsesdontstop" / "market-history"


def test_env_points_research_at_another_history_copy(monkeypatch, tmp_path):
    monkeypatch.setenv("HDS_MARKET_HISTORY", str(tmp_path))
    (tmp_path / "SPY.csv").write_text("day,open,high,low,close,volume\n2016-01-04,1,2,0.5,1.5,100.0\n")
    assert rec.default_folder() == tmp_path
    assert rec.read_history(rec.default_folder(), ["SPY"])["SPY"][0].close == 1.5
