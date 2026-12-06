"""仕込みテスト: 答えが分かっている作り物の株価で、成績の測定(fujiko.backtest → sizing.simulate_portfolio)を確かめる。
シグナルは直接置くので、Ace・Kingなどの判定条件そのものは対象外。"""
import contextlib
import io
import unittest

import numpy as np
import pandas as pd

import fujiko
import sizing

DAYS, TICKERS, EVERY = 1600, 20, 80   # EVERYは最大保有60日より長く(保有中に次の仕込みが重ならないように)
COST = 0.2


def market(drift_after=0.0, jump_on_signal=0.0, seed=0):
    """値動きはランダム(平均0)。drift_after: シグナル翌日から10日間の上乗せ。jump_on_signal: シグナル当日だけの上乗せ。
    始値は前日の終値"""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2022-01-03", periods=DAYS)
    frames = []
    for k in range(TICKERS):
        ret = rng.normal(0.0, 0.01, DAYS)
        sig = np.zeros(DAYS, dtype=bool)
        for i in range(20 + k, DAYS - 61, EVERY):
            sig[i] = True
            ret[i] += jump_on_signal
            ret[i + 1:i + 11] += drift_after
        close = 1000 * np.cumprod(1 + ret)
        opens = np.concatenate([[1000.0], close[:-1]])
        frames.append(pd.DataFrame({"Ticker": f"T{k:02d}", "Open": opens, "Close": close,
                                    "ATR14": close * 0.02, "Sig": sig}, index=idx))
    return pd.concat(frames)


def measure(df):
    trades = []
    with contextlib.redirect_stdout(io.StringIO()):
        fujiko.backtest(df, "Sig", {}, trades_out=trades, txn_cost_pct=COST)
    closes = {t: d["Close"] for t, d in df.groupby("Ticker")}
    avg = float(np.mean([t["pnl_pct"] for t in trades]))
    return len(trades), avg, sizing.simulate_portfolio(trades, closes, 1_000_000)["final_return_pct"]


class PlantedEdge(unittest.TestCase):
    def test_planted_edge_is_detected(self):
        for seed in range(3):
            n, avg, total = measure(market(drift_after=0.01, seed=seed))
            self.assertGreater(n, 300)
            self.assertGreater(avg, 5.0)
            self.assertGreater(total, 50.0)

    def test_no_edge_shows_no_profit_per_trade(self):
        for seed in range(3):
            _, avg, _ = measure(market(seed=seed))
            self.assertLess(abs(avg + COST), 1.0)   # 平均はおおむね「コスト分のマイナス」

    def test_move_on_signal_day_is_not_counted(self):
        """シグナル当日の急騰は、翌日の始値で買うので成績に入らない(先読みの確認)"""
        for seed in range(3):
            _, avg, _ = measure(market(jump_on_signal=0.10, seed=seed))
            self.assertLess(abs(avg + COST), 1.0)


if __name__ == "__main__":
    unittest.main()
