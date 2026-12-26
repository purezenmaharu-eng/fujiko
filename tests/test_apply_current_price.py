"""apply_current_price(ラジ株ナビの株価・時価総額だけを今日の値に差し替える)のテスト。
ネットワーク・シートには触れない。fujiko.py は読み込み時に初期化が走るため、関数だけをASTで取り出す。
"""
import ast
import copy
import os
import unittest
from unittest import mock

FUJIKO_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fujiko.py")
NAMES = {"apply_current_price", "evy_valuation", "kabuojisan_valuation", "kabuojisan_health_score",
         "indicator_trap_check", "build_fundamental_commentaries"}


def _load():
    with open(FUJIKO_PATH, encoding="utf-8") as f:
        source = f.read()
    nodes = [n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name in NAMES]
    ns = {"time": mock.Mock(), "_gemini_usage_flush": lambda: None, "_gemini_disabled": True, "GEMINI_API_KEY": "",
          "RADIKABUNAVI_API_KEY": "x", "_radikabunavi_disabled": False}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), FUJIKO_PATH, "exec"), ns)
    return ns


NS = _load()
apply = NS["apply_current_price"]


def radi():
    """決算期末: 株価1000円・時価総額1000億円"""
    year = {"netSales": 1000e8, "operatingIncome": 100e8, "netIncome": 70e8, "eps": 100.0, "bps": 800.0,
            "ebitda": 125e8, "marketCap": 1000e8, "interestBearingDebt": 0, "netCash": 0,
            "equityRatio": 60.0, "equity": 800e8}
    fin = {"fiscalYears": {"2025-03-31": dict(year), "2026-03-31": dict(year)}}
    score = {"axes": {"growth": 50}, "idealPrice": {"pseudoPrice": 1000.0, "epsAnchor": 100.0, "verdict": "割安"}}
    return fin, score


def yahoo(price=2000.0, cap=2000e8):
    """今日: 株価2000円・時価総額2000億円"""
    return ({"fiscalYears": {"latest": {"marketCap": cap, "eps": 1.0}}}, {"idealPrice": {"pseudoPrice": price}})


class TestApplyCurrentPrice(unittest.TestCase):
    def test_only_price_and_market_cap_change(self):
        rf, rs = radi()
        fin, score = apply(rf, rs, *yahoo())
        want_f, want_s = radi()
        want_f["fiscalYears"]["2026-03-31"]["marketCap"] = 2000e8
        want_s["idealPrice"]["pseudoPrice"] = 2000.0
        self.assertEqual(fin, want_f)
        self.assertEqual(score, want_s)

    def test_input_is_not_modified(self):
        rf, rs = radi()
        before = copy.deepcopy((rf, rs))
        apply(rf, rs, *yahoo())
        self.assertEqual((rf, rs), before)

    def test_missing_today_value_does_not_fall_back_to_old_price(self):
        fin, score = apply(*radi(), None, None)
        self.assertIsNone(score["idealPrice"]["pseudoPrice"])
        self.assertIsNone(fin["fiscalYears"]["2026-03-31"]["marketCap"])
        self.assertIsNone(NS["evy_valuation"](fin, score))
        self.assertIsNone(NS["kabuojisan_valuation"](fin, score))

    def test_missing_financials(self):
        fin, score = apply(None, radi()[1], *yahoo())
        self.assertIsNone(fin)
        self.assertEqual(score["idealPrice"]["pseudoPrice"], 2000.0)

    def test_commentaries_use_today_price(self):
        rf, rs = radi()
        with mock.patch.dict(NS, {"get_fundamental_data_yfinance": lambda t: yahoo(),
                                  "get_fundamental_data": lambda t: (rf, rs)}):
            _, vals = NS["build_fundamental_commentaries"](["1234.T"], {})
        v = vals["1234.T"]
        self.assertEqual(v["evy"]["pseudoPrice"], 2000.0)          # 適正1400円に対し割高(期末1000円なら割安)
        self.assertEqual(v["evy"]["label"], "割高")
        self.assertEqual(v["kabuojisan"]["pseudoPrice"], 2000.0)
        self.assertEqual(v["kabuojisan"]["evEbitda"], 16.0)        # 2000億/125億(期末なら8倍)
        self.assertFalse(v["kabuHealth"]["checks"]["evEbitdaOk"])
        self.assertEqual(v["radi"]["pseudoPrice"], 1000.0)         # ラジ株ナビ自身の判定欄は変えない

    def test_radi_score_missing_keeps_yahoo_price(self):
        with mock.patch.dict(NS, {"get_fundamental_data_yfinance": lambda t: yahoo(),
                                  "get_fundamental_data": lambda t: (radi()[0], None)}):
            _, vals = NS["build_fundamental_commentaries"](["1234.T"], {})
        self.assertEqual(vals["1234.T"]["evy"]["pseudoPrice"], 2000.0)


if __name__ == "__main__":
    unittest.main()
