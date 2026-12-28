"""백테스트 계산 규칙 고정(2026-12-28 근본 수정)."""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from agent_runtime.tool.backtest import run_backtest as bt
from agent_runtime.tool.backtest.factors import ScreenError, build_screen

PER_ROE = [{"metric": "per", "operator": "<=", "value": 10}, {"metric": "roe", "operator": ">=", "value": 15}]


def weekdays(start: date, end: date) -> list[date]:
    return [d for i in range((end - start).days + 1) if (d := start + timedelta(i)).weekday() < 5]


class FakeDb:
    """종목 1은 매일 오르다 12월에만 반토막 났다 돌아온다. 지수는 제자리."""

    def __init__(self) -> None:
        self.days = weekdays(date(2023, 1, 2), date(2026, 12, 24))
        self.screens: list[str] = []

    def __call__(self, sql: str):
        if "benchmark_daily_prices" in sql:
            return [], [{"d": str(d), "close": 100.0} for d in self.days]
        if "MAX(d." in sql:
            return [], [{"d": str(self.days[-1])}]
        if "stock_id IN (" in sql and "BETWEEN DATE" in sql:
            return [], [{"stock_id": 1, "d": str(d), "close": 50.0 if d == date(2025, 5, 7) else 100.0} for d in self.days]
        self.screens.append(sql)
        return [], [{"stock_id": 1}]


def run(db, **kw):
    args = {"universe": "KOSPI", "years": 3, "months": 0, "rebalance": "quarterly"} | kw
    return bt.run_backtest(db, build_screen(universe="KOSPI", conditions=PER_ROE), **args)


def test_three_years_means_three_years_to_last_trading_day():
    res = run(FakeDb())
    assert (res["start"], res["end"]) == ("2023-12-25", "2026-12-24")
    assert res["period_returns"][-1]["period"].endswith("2026-12-24")
    assert not res["truncated"]


def test_mdd_uses_daily_closes_not_quarter_ends():
    res = run(FakeDb())
    assert res["mdd_pct"] < -49
    assert res["mdd_to"] == "2025-05-07"


def test_excess_is_recomputable_from_reported_numbers():
    res = run(FakeDb())
    assert res["excess_total_pct"] == pytest.approx(res["total_return_pct"] - res["benchmark_total_return_pct"], abs=0.02)
    assert res["excess_return_pct"] == pytest.approx(res["cagr_pct"] - res["benchmark_cagr_pct"], abs=0.02)


def test_screening_only_sees_the_day_before_purchase():
    db = FakeDb()
    run(db)
    assert "TO_DATE('2023-12-24'" in db.screens[0]
    assert all("{as_of_date}" not in s for s in db.screens)


def test_under_one_year_is_not_annualised():
    res = run(FakeDb(), months=3, rebalance="monthly")
    assert res["cagr_pct"] is None and res["sharpe_ratio"] is None
    text = bt.describe(res, universe="KOSPI", rebalance="monthly", labels=["PER <= 10"], extra=False)
    assert "1년 미만" in text


def test_no_holdings_anywhere_is_an_error_not_zero_return():
    class Empty(FakeDb):
        def __call__(self, sql):
            cols, rows = super().__call__(sql)
            return (cols, []) if sql.startswith("WITH") else (cols, rows)

    assert "error" in run(Empty())


def test_suspended_stock_keeps_last_price():
    days = weekdays(date(2026, 1, 5), date(2026, 1, 9))
    n, path = bt.period_path({1: {days[0]: 100.0, days[1]: 80.0}, 2: {days[1]: 10.0}}, days)
    assert n == 1 and path == [1.0, 0.8, 0.8, 0.8, 0.8]


def test_same_conditions_make_same_sql():
    assert build_screen(universe="KOSPI", conditions=PER_ROE).sql == build_screen(universe="KOSPI", conditions=[dict(c) for c in PER_ROE]).sql


@pytest.mark.parametrize("sql", [
    "SELECT stock_id FROM financial_statements WHERE accounting_date <= TO_DATE('{as_of_date}','YYYY-MM-DD')",
    "SELECT stock_id FROM daily_prices",
    "SELECT stock_id FROM daily_prices WHERE \"date\" > SYSDATE - 5 AND \"date\" <= TO_DATE('{as_of_date}','YYYY-MM-DD')",
])
def test_unsafe_screening_sql_is_rejected(sql):
    with pytest.raises(ScreenError):
        build_screen(universe="KOSPI", screening_sql=sql)


def test_bad_conditions_are_rejected():
    for cond in ({"metric": "peg", "operator": "<", "value": 1}, {"metric": "per", "operator": "=", "value": 1}, {"metric": "per", "operator": "<", "value": "1; drop"}):
        with pytest.raises(ScreenError):
            build_screen(universe="KOSPI", conditions=[cond])
    with pytest.raises(ScreenError):
        build_screen(universe="US", conditions=[{"metric": "market_cap", "operator": ">", "value": 1}])
