import sys
import types
import unittest

sys.modules.setdefault("oracledb", types.SimpleNamespace(connect=lambda **_: None))

from agent_runtime.tool.portfolio.save_portfolio import apply_weights, resolve_holdings

DB = [
    {"ticker": "008930", "name": "한미사이언스", "close": 61300},
    {"ticker": "175330", "name": "JB금융지주", "close": 24500},
    {"ticker": "0048K0", "name": "KODEX 차이나휴머노이드로봇", "close": 7430},
    {"ticker": "0053L0", "name": "TIGER 차이나휴머노이드로봇", "close": 7000},
]


def fake_runner(sql: str):
    rows = [r for r in DB if f"'{r['ticker']}'" in sql or f"'{''.join(r['name'].upper().split())}'" in sql]
    return ["ticker", "name", "close"], rows


class SavePortfolioResolveTest(unittest.TestCase):
    def test_resolves_by_ticker_and_exact_name(self):
        resolved, unresolved = resolve_holdings(
            [{"name": "한미사이언스", "quantity": 4}, {"name": "jb금융지주", "quantity": "10"}, {"ticker": "0048K0", "quantity": 50}], fake_runner
        )
        self.assertEqual([r["ticker"] for r in resolved], ["008930", "175330", "0048K0"])
        self.assertEqual(resolved[1]["quantity"], 10.0)
        self.assertEqual(unresolved, [])

    def test_unknown_or_partial_name_is_not_guessed(self):
        # "차이나휴머노이드" 는 KODEX·TIGER 둘 다 될 수 있다 — 추측해서 저장하지 않는다
        resolved, unresolved = resolve_holdings([{"name": "차이나휴머노이드", "quantity": 50}, {"name": "쓰리비리언", "quantity": 20}], fake_runner)
        self.assertEqual(resolved, [])
        self.assertEqual(len(unresolved), 2)

    def test_sql_is_not_injectable_through_name(self):
        captured = {}

        def runner(sql: str):
            captured["sql"] = sql
            return ["ticker", "name", "close"], []

        resolve_holdings([{"name": "x') OR 1=1 --"}, {"ticker": "00593'; DROP"}], runner)
        self.assertIn("'X'')OR1=1--'", captured["sql"])
        self.assertNotIn("DROP", captured["sql"])

    def test_weights_from_quantities(self):
        rows = [{"ticker": "A", "quantity": 4, "close": 61300}, {"ticker": "B", "quantity": 10, "close": 24500}]
        apply_weights(rows)
        self.assertAlmostEqual(rows[0]["weight"] + rows[1]["weight"], 100, places=1)
        self.assertEqual(rows[0]["weight"], 50.02)

    def test_weights_fall_back_when_quantity_missing(self):
        rows = [{"ticker": "A", "quantity": 4, "close": 100, "weight": None}, {"ticker": "B", "quantity": None, "close": 100, "weight": 30}]
        apply_weights(rows)
        self.assertEqual([r["weight"] for r in rows], [0, 30.0])


if __name__ == "__main__":
    unittest.main()
