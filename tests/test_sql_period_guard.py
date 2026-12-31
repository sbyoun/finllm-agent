import re
from pathlib import Path

import pytest

from agent_runtime.tool.sql.period_guard import FinancialPeriodError, check_financial_period
from agent_runtime.tool.sql.run_sql import RunSQLAction, make_run_sql_tool

# 2026-12-29 운영에서 실제로 실행된 모양
ALL_TIME_MAX = """
WITH fin AS (
  SELECT stock_id, MAX(CASE WHEN account_id = 156 THEN value END) AS dps,
         MAX(CASE WHEN account_id = 159 THEN value END) AS op_margin
  FROM financial_statements GROUP BY stock_id)
SELECT s.ticker, fin.dps FROM stocks s JOIN fin ON fin.stock_id = s.id
"""
RANKED = """
WITH f AS (SELECT stock_id, account_id, value,
    ROW_NUMBER() OVER (PARTITION BY stock_id, account_id ORDER BY year DESC, quarter DESC) rn
  FROM financial_statements WHERE account_id IN (156, 159))
SELECT stock_id, SUM(CASE WHEN account_id = 156 AND rn <= 4 THEN value END) dps_ttm,
       MAX(CASE WHEN account_id = 159 AND rn = 1 THEN value END) opm FROM f GROUP BY stock_id
"""


@pytest.mark.parametrize("sql", [
    ALL_TIME_MAX,
    "select fs.stock_id, max(fs.value) from financial_statements fs where fs.account_id=6597 group by fs.stock_id",
    # 기간을 보여 주기만 하고 거르지 않는다
    "select stock_id, max(year) y, max(case when account_id=159 then value end) v from financial_statements group by stock_id",
    # 안쪽 다른 쿼리의 year 는 이 집계의 기간 조건이 아니다
    "select a.v from (select max(value) v from financial_statements where account_id=1) a, (select year from t) b",
    "select 1 from dual union all select max(value) from financial_statements where account_id=145",
])
def test_blocks_all_time_aggregate(sql):
    with pytest.raises(FinancialPeriodError):
        check_financial_period(sql)


@pytest.mark.parametrize("sql", [
    RANKED,
    "select max(case when account_id=6597 then value end) from financial_statements where year=2026 and quarter=3 group by stock_id",
    "select year, quarter, max(case when account_id=6597 then value end) from financial_statements group by year, quarter",
    "select max(case when account_id=6597 and year=2025 then value end) from financial_statements group by stock_id",
    "select max(value) keep (dense_rank last order by year, quarter) from financial_statements where account_id=6579 group by stock_id",
    "select max(value) from financial_statements f where accounting_date=(select max(accounting_date) from financial_statements)",
    "select max(close) from daily_prices",
    "select max(accounting_date) from financial_statements",
])
def test_allows_period_bound(sql):
    check_financial_period(sql)


def test_blocks_quarterly_dps_yield_and_quarterly_per():
    latest = "(select stock_id, value {1}, row_number() over (partition by stock_id order by year desc, quarter desc) rn from financial_statements where account_id = {0})"
    with pytest.raises(FinancialPeriodError):
        check_financial_period(f"select d.dps / p.close * 100 from {latest.format(156, 'dps')} d join p on p.stock_id=d.stock_id where d.rn=1")
    with pytest.raises(FinancialPeriodError):
        check_financial_period(f"select p.close / nullif(e.eps,0) from {latest.format(151, 'eps')} e join p on p.stock_id=e.stock_id where e.rn=1")
    check_financial_period(f"select d.dps * 4 / p.close * 100 from {latest.format(156, 'dps')} d join p on p.stock_id=d.stock_id where d.rn=1")
    # 한국 EPS(6580)·주당순자산은 이 규칙 대상이 아니다
    check_financial_period(f"select p.close / nullif(e.bps,0) from {latest.format(6582, 'bps')} e join p on p.stock_id=e.stock_id where e.rn=1")

    # EPS 를 함께 보여 주더라도 수익률(종가 ÷ 과거 종가)은 막지 않는다
    check_financial_period(f"select e.eps, (p.close / h.close - 1) * 100 from {latest.format(152, 'eps')} e join p on 1=1 join h on 1=1 where e.rn=1")


def test_tool_does_not_run_blocked_sql():
    ran = []
    tool = make_run_sql_tool(lambda sql: (ran.append(sql), ([], []))[1])
    with pytest.raises(FinancialPeriodError) as e:
        tool.executor(RunSQLAction(sql=ALL_TIME_MAX))
    assert not ran and "rn<=4" in str(e.value)


def test_guide_examples_pass_the_guard():
    for name in ("schema_guide.md", "schema_guide_compact.md"):
        for sql in re.findall(r"```sql\n(.*?)```", Path("skills", name).read_text(), re.S):
            check_financial_period(sql)
