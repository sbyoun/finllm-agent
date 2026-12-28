"""백테스트 종목 선정 SQL 생성기 — 재무 조건은 모델이 SQL 로 쓰지 않고 여기서 만든다.

모델이 쓴 SQL 은 분기 말 날짜(accounting_date)만 비교해 아직 발표되지 않은 실적을 쓰고,
연초부터의 누적 EPS 를 연간 EPS 처럼 나눴다(2026-12-28: 3년 +147% 가 실제로는 그보다 훨씬 낮았다).
여기서는 두 가지를 항상 지킨다.
  - 발표일: 한국은 사업보고서 90일·분기보고서 45일, 미국은 60일이 지난 결산만 쓴다.
  - 이익·매출은 최근 4개 분기 합(TTM).
힌트(MATERIALIZE·INDEX)는 속도용이다. 없으면 중간 표를 여러 번 다시 계산해 한 번에 3.5초가 걸린다.
{as_of_date} 는 매수 전날이다. 가격은 그날까지의 마지막 종가를 쓴다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

KR_UNIVERSES = {"KOSPI", "KOSDAQ", "KR", "ALL"}
US_UNIVERSES = {"US", "SP500", "NASDAQ"}
OPERATORS = ("<=", "<", ">=", ">", "between")

# metric: (표시 이름, 설명)
METRICS: dict[str, tuple[str, str]] = {
    "per": ("PER", "주가/최근 4개 분기 EPS. 적자 기업은 제외"),
    "pbr": ("PBR", "주가/주당순자산. 자본잠식 제외"),
    "roe": ("ROE(%)", "최근 4개 분기 순이익/자기자본"),
    "roa": ("ROA(%)", "최근 4개 분기 순이익/총자산"),
    "operating_margin": ("영업이익률(%)", "최근 4개 분기"),
    "net_margin": ("순이익률(%)", "최근 4개 분기"),
    "debt_ratio": ("부채비율(%)", "부채/자본"),
    "revenue_growth": ("매출 증가율(%)", "최근 4개 분기 합의 전년 대비"),
    "operating_income_growth": ("영업이익 증가율(%)", "최근 4개 분기 합의 전년 대비, 전년 흑자만"),
    "net_income_growth": ("순이익 증가율(%)", "최근 4개 분기 합의 전년 대비, 전년 흑자만"),
    "market_cap": ("시가총액(억원)", "한국만. 현재 상장주식수로 근사"),
}
_PER_SHARE = {"per", "pbr", "roe"}
_FLOW = {"roa", "operating_margin", "net_margin", "debt_ratio", "revenue_growth", "operating_income_growth", "net_income_growth"}

_ASOF = "TO_DATE('{as_of_date}','YYYY-MM-DD')"


class ScreenError(ValueError):
    """모델에게 그대로 돌려줄 수 있는 입력 오류."""


@dataclass(slots=True)
class Screen:
    sql: str
    labels: list[str]
    conditions: list[dict]


def is_us(universe: str) -> bool:
    return universe in US_UNIVERSES


def _num(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ScreenError(f"조건 값은 숫자여야 합니다: {value!r}")
    return float(value)


def _condition(raw: dict) -> tuple[str, str, dict]:
    metric = str(raw.get("metric", "")).strip().lower()
    op = str(raw.get("operator", "")).strip().lower()
    if metric not in METRICS:
        raise ScreenError(f"지원하지 않는 재무 지표입니다: {metric or '(없음)'}. 가능: {', '.join(METRICS)}")
    if op not in OPERATORS:
        raise ScreenError(f"지원하지 않는 비교입니다: {op or '(없음)'}. 가능: {', '.join(OPERATORS)}")
    value = _num(raw.get("value"))
    label = METRICS[metric][0]
    if op == "between":
        high = _num(raw.get("value2"))
        low, high = min(value, high), max(value, high)
        return f"f.{metric} BETWEEN {low!r} AND {high!r}", f"{label} {low:g}–{high:g}", {"metric": label, "operator": " ", "value": f"{low:g}–{high:g}"}
    return f"f.{metric} {op} {value!r}", f"{label} {op} {value:g}", {"metric": label, "operator": op, "value": value}


def _check_extra_sql(sql: str) -> str:
    text = sql.strip().rstrip(";").strip()
    if re.search(r"financial_statements|financial_accounts", text, re.I):
        raise ScreenError(
            "screening_sql 에서 financial_statements 를 쓸 수 없습니다. PER·ROE·부채비율·증가율 같은 재무 조건은 conditions(또는 rank_by)로 넘기세요. "
            f"가능한 지표: {', '.join(METRICS)}. 목록에 없는 지표는 백테스트할 수 없다고 사용자에게 알리세요."
        )
    if "{as_of_date}" not in text:
        raise ScreenError("screening_sql 에 {as_of_date} 가 없습니다. 날짜 조건을 TO_DATE('{as_of_date}','YYYY-MM-DD') 이하로 묶으세요.")
    if re.search(r"\b(sysdate|current_date|systimestamp|current_timestamp)\b", text, re.I):
        raise ScreenError("screening_sql 에 오늘 날짜(SYSDATE 등)를 쓸 수 없습니다. {as_of_date} 를 쓰세요.")
    return text


def _universe_filter(universe: str) -> str:
    if universe == "NASDAQ":
        return ("s.country = 'US' AND s.instrument_type = 'stock' AND s.ticker IN "
                "(SELECT symbol FROM us_stock_snapshots WHERE exchange = 'NAS')")
    if universe in US_UNIVERSES:
        return "s.country = 'US' AND s.instrument_type = 'stock' AND s.market <> 'ETF'"
    base = "s.country = 'KR' AND s.instrument_type = 'stock' AND SUBSTR(s.ticker, -1) = '0'"  # 끝자리 0 = 보통주
    return f"{base} AND s.market = '{universe}'" if universe in {"KOSPI", "KOSDAQ"} else f"{base} AND s.market <> 'KONEX'"


def _price_cte() -> str:
    return f"""px AS (
  SELECT /*+ MATERIALIZE */ stock_id, MAX(close) KEEP (DENSE_RANK LAST ORDER BY "date") AS close
  FROM daily_prices WHERE "date" <= {_ASOF} AND "date" > {_ASOF} - 14 GROUP BY stock_id
)"""


def _published(us: bool) -> str:
    # as_of 는 매수 전날이라 매수일(+1) 기준으로 센다. 4/1·6/1·9/1·12/1 에 직전 분기가 막 쓰이게 된다.
    lag = "60" if us else "CASE WHEN quarter = 4 THEN 91 ELSE 46 END"
    return f"LAST_DAY(accounting_date) + {lag} <= {_ASOF} + 1"


def _quarters_cte(us: bool) -> str:
    """최근 4개 분기 합과 그 전 4개 분기 합. 분기가 비면 쓰지 않는다."""
    ids = dict(rev=131, op=138, ni=145, assets=183, liab=196, equity=200) if us else dict(
        rev=12420, op=12418, ni=12417, assets=12209, liab=12193, equity=12208)
    pivots = ", ".join(f"MAX(CASE WHEN account_id = {i} THEN value END) AS {n}" for n, i in ids.items())
    calendar = "" if us else " AND EXTRACT(MONTH FROM accounting_date) = quarter * 3"
    sums = ", ".join(
        f"CASE WHEN COUNT(CASE WHEN rn <= 4 THEN {n} END) = 4 THEN SUM(CASE WHEN rn <= 4 THEN {n} END) END AS {n}, "
        f"CASE WHEN COUNT(CASE WHEN rn > 4 THEN {n} END) = 4 THEN SUM(CASE WHEN rn > 4 THEN {n} END) END AS {n}_prev"
        for n in ("rev", "op", "ni"))
    # 재무상태표 항목이 최신 분기에 비어 있으면 직전 분기 값을 쓴다
    lasts = ", ".join(
        f"MAX(CASE WHEN rn <= 2 THEN {n} END) KEEP (DENSE_RANK LAST ORDER BY CASE WHEN rn <= 2 AND {n} IS NOT NULL THEN accounting_date END NULLS FIRST) AS {n}"
        for n in ("assets", "liab", "equity"))
    return f"""fq AS (
  SELECT /*+ MATERIALIZE INDEX(financial_statements) */ stock_id, accounting_date, {pivots}
  FROM financial_statements
  WHERE stock_id IN (SELECT id FROM stocks WHERE country = '{"US" if us else "KR"}' AND instrument_type = 'stock') AND account_id IN ({", ".join(map(str, ids.values()))}) AND accounting_date > ADD_MONTHS({_ASOF}, -34){calendar}
    AND {_published(us)}
  GROUP BY stock_id, accounting_date
), fr AS (
  SELECT fq.*, ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY accounting_date DESC) AS rn FROM fq
), fl AS (
  SELECT /*+ MATERIALIZE */ stock_id, {sums}, {lasts}
  FROM fr WHERE rn <= 8 GROUP BY stock_id
  HAVING MAX(accounting_date) > ADD_MONTHS({_ASOF}, -8)
    AND MONTHS_BETWEEN(MAX(accounting_date), MIN(CASE WHEN rn <= 4 THEN accounting_date END)) < 10
    AND MONTHS_BETWEEN(MAX(accounting_date), MIN(accounting_date)) < 22
)"""


def _per_share_cte(us: bool) -> str:
    if us:
        return f"""eq AS (
  SELECT /*+ MATERIALIZE INDEX(financial_statements) */ stock_id, accounting_date, MAX(CASE WHEN account_id = 151 THEN value END) AS eps, MAX(CASE WHEN account_id = 209 THEN value END) AS bps
  FROM financial_statements
  WHERE stock_id IN (SELECT id FROM stocks WHERE country = '{"US" if us else "KR"}' AND instrument_type = 'stock') AND account_id IN (151, 209) AND accounting_date > ADD_MONTHS({_ASOF}, -20) AND {_published(us)}
  GROUP BY stock_id, accounting_date
), er AS (
  SELECT eq.*, ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY accounting_date DESC) AS rn FROM eq WHERE eps IS NOT NULL
), ps AS (
  SELECT /*+ MATERIALIZE */ er.stock_id, SUM(er.eps) AS eps,
    (SELECT MAX(b.bps) KEEP (DENSE_RANK LAST ORDER BY b.accounting_date) FROM eq b WHERE b.stock_id = er.stock_id AND b.bps IS NOT NULL) AS bps
  FROM er WHERE rn <= 4 GROUP BY er.stock_id
  HAVING COUNT(*) = 4 AND MAX(accounting_date) > ADD_MONTHS({_ASOF}, -8)
    AND MONTHS_BETWEEN(MAX(accounting_date), MIN(accounting_date)) < 10
)"""
    # 한국 EPS 는 연초부터 누적이다. TTM = 이번 누적 + 작년 연간 − 작년 같은 분기 누적.
    # 6580·6582 는 액면분할이 반영돼 수정주가와 맞지만 2026년 2분기에서 끝난다. 그 뒤 분기만 공시 원본(12223·12233)을 잇는다.
    # 6580·6582 의 0 은 빈 값을 채운 것이라 버린다. 12월 결산이 아닌 법인은 누적 기준이 달라 뺀다(공시 원본의 분기와 달이 어긋난 종목).
    # 그 계열이 멈춘 뒤(2026-09-30) 주식 수가 크게 바뀐 종목은 주당 값의 기준이 어긋나므로 뺀다.
    return f"""eq AS (
  SELECT /*+ MATERIALIZE INDEX(financial_statements) */ stock_id, accounting_date, quarter,
    COALESCE(MAX(CASE WHEN account_id = 6580 THEN NULLIF(value, 0) END), MAX(CASE WHEN account_id = 12223 THEN value END)) AS eps,
    COALESCE(MAX(CASE WHEN account_id = 6582 THEN NULLIF(value, 0) END), MAX(CASE WHEN account_id = 12233 THEN value END)) AS bps
  FROM financial_statements
  WHERE stock_id IN (SELECT id FROM stocks WHERE country = '{"US" if us else "KR"}' AND instrument_type = 'stock') AND account_id IN (6580, 6582, 12223, 12233) AND accounting_date > ADD_MONTHS({_ASOF}, -24)
    AND EXTRACT(MONTH FROM accounting_date) = quarter * 3 AND {_published(us)}
  GROUP BY stock_id, accounting_date, quarter
), er AS (
  SELECT eq.*, ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY accounting_date DESC) AS rn FROM eq WHERE eps IS NOT NULL
), offcal AS (
  SELECT DISTINCT stock_id FROM financial_statements
  WHERE account_id = 12233 AND EXTRACT(MONTH FROM accounting_date) <> quarter * 3 AND accounting_date > ADD_MONTHS({_ASOF}, -24) AND stock_id IS NOT NULL
), rebased AS (
  SELECT st.id AS stock_id FROM kr_stock_snapshots k JOIN stocks st ON st.ticker = k.ticker AND st.country = 'KR'
  WHERE k."date" >= DATE '2026-09-28' AND k.listed_shares > 0
  GROUP BY st.id
  HAVING MAX(k.listed_shares) KEEP (DENSE_RANK LAST ORDER BY k."date") / MAX(k.listed_shares) KEEP (DENSE_RANK FIRST ORDER BY k."date") NOT BETWEEN 0.67 AND 1.5
), ps AS (
  SELECT /*+ MATERIALIZE */ c.stock_id, CASE WHEN c.quarter = 4 THEN c.eps ELSE c.eps + y.eps - p.eps END AS eps, c.bps
  FROM er c
  LEFT JOIN eq y ON y.stock_id = c.stock_id AND y.accounting_date = ADD_MONTHS(c.accounting_date, -3 * c.quarter)
  LEFT JOIN eq p ON p.stock_id = c.stock_id AND p.accounting_date = ADD_MONTHS(c.accounting_date, -12)
  WHERE c.rn = 1 AND c.accounting_date > ADD_MONTHS({_ASOF}, -8)
    AND c.stock_id NOT IN (SELECT stock_id FROM rebased)
    AND c.stock_id NOT IN (SELECT stock_id FROM offcal)
)"""


def _cap_cte() -> str:
    return """sh AS (
  SELECT st.id AS stock_id, MAX(k.listed_shares) KEEP (DENSE_RANK LAST ORDER BY k."date") AS shares
  FROM kr_stock_snapshots k JOIN stocks st ON st.ticker = k.ticker AND st.country = 'KR'
  WHERE k."date" >= (SELECT MAX("date") - 10 FROM kr_stock_snapshots) GROUP BY st.id
)"""


def build_screen(
    *, universe: str, conditions: list[dict] | None = None, rank_by: list[dict] | None = None,
    top_n: int | None = None, screening_sql: str = "",
) -> Screen:
    """조건을 {as_of_date} 자리표시자가 든 SQL 하나로 만든다. 결과 열은 stock_id."""
    if universe not in KR_UNIVERSES | US_UNIVERSES:
        raise ScreenError(f"지원하지 않는 시장입니다: {universe}")
    us = is_us(universe)
    parsed = [_condition(c) for c in conditions or []]
    ranks: list[tuple[str, str]] = []
    for r in rank_by or []:
        metric = str(r.get("metric", "")).strip().lower()
        if metric not in METRICS:
            raise ScreenError(f"지원하지 않는 순위 지표입니다: {metric or '(없음)'}. 가능: {', '.join(METRICS)}")
        ranks.append((metric, "DESC" if str(r.get("direction", "")).lower() == "desc" else "ASC"))
    if bool(ranks) != bool(top_n):
        raise ScreenError("rank_by 와 top_n 은 함께 써야 합니다.")
    if top_n is not None and not 1 <= int(top_n) <= 200:
        raise ScreenError("top_n 은 1부터 200까지입니다.")
    extra = _check_extra_sql(screening_sql) if screening_sql.strip() else ""
    if not parsed and not ranks and not extra:
        raise ScreenError("조건이 없습니다. conditions, rank_by, screening_sql 중 하나는 있어야 합니다.")
    used = {str(c["metric"]).strip().lower() for c in conditions or []} | {m for m, _ in ranks}
    if us and "market_cap" in used:
        raise ScreenError("미국 시가총액 이력이 없어 시가총액 조건으로 백테스트할 수 없습니다.")

    labels = [p[1] for p in parsed]
    stored = [p[2] for p in parsed]
    if ranks:
        text = "·".join(f"{METRICS[m][0]} {'높은' if d == 'DESC' else '낮은'} 순" for m, d in ranks)
        labels.append(f"{text} 상위 {int(top_n or 0)}종목")
        stored.append({"metric": text, "operator": " 상위 ", "value": int(top_n or 0)})

    if not used:
        # 재무 조건이 없으면 모델의 SQL 에 시장 필터만 더한다
        return Screen(f"SELECT DISTINCT x.stock_id FROM (\n{extra}\n) x JOIN stocks s ON s.id = x.stock_id WHERE {_universe_filter(universe)}", labels, stored)

    ctes, joins, cols = [_price_cte()], ["JOIN px ON px.stock_id = s.id"], []
    if used & _PER_SHARE:
        ctes.append(_per_share_cte(us))
        joins.append("LEFT JOIN ps ON ps.stock_id = s.id")
        cols += [
            "CASE WHEN ps.eps > 0 THEN px.close / ps.eps END AS per",
            "CASE WHEN ps.bps > 0 THEN px.close / ps.bps END AS pbr",
            "CASE WHEN ps.bps > 0 THEN ps.eps / ps.bps * 100 END AS roe",
        ]
    if used & _FLOW:
        ctes.append(_quarters_cte(us))
        joins.append("LEFT JOIN fl ON fl.stock_id = s.id")
        cols += [
            "CASE WHEN fl.assets > 0 THEN fl.ni / fl.assets * 100 END AS roa",
            "CASE WHEN fl.rev > 0 THEN fl.op / fl.rev * 100 END AS operating_margin",
            "CASE WHEN fl.rev > 0 THEN fl.ni / fl.rev * 100 END AS net_margin",
            "CASE WHEN fl.equity > 0 THEN fl.liab / fl.equity * 100 END AS debt_ratio",
            "CASE WHEN fl.rev_prev > 0 THEN (fl.rev / fl.rev_prev - 1) * 100 END AS revenue_growth",
            "CASE WHEN fl.op_prev > 0 THEN (fl.op / fl.op_prev - 1) * 100 END AS operating_income_growth",
            "CASE WHEN fl.ni_prev > 0 THEN (fl.ni / fl.ni_prev - 1) * 100 END AS net_income_growth",
        ]
    if "market_cap" in used:
        ctes.append(_cap_cte())
        joins.append("LEFT JOIN sh ON sh.stock_id = s.id")
        cols.append("px.close * sh.shares * 1000 / 1e8 AS market_cap")
    where = [_universe_filter(universe)]
    if extra:
        where.append(f"s.id IN (SELECT stock_id FROM (\n{extra}\n))")
    join_text = "\n  ".join(joins)
    ctes.append(f"f AS (\n  SELECT s.id AS stock_id, s.ticker, {', '.join(cols)}\n  FROM stocks s\n  {join_text}\n  WHERE {' AND '.join(where)}\n)")
    tests = [p[0] for p in parsed] + [f"f.{m} IS NOT NULL" for m, _ in ranks]
    body = f"SELECT f.stock_id FROM f WHERE {' AND '.join(tests)}"
    if ranks:
        score = " + ".join(f"RANK() OVER (ORDER BY f.{m} {d})" for m, d in ranks)
        body = (f"SELECT stock_id FROM (SELECT f.stock_id, f.ticker, {score} AS score FROM f WHERE {' AND '.join(tests)}) "
                f"ORDER BY score, ticker FETCH FIRST {int(top_n or 0)} ROWS ONLY")
    return Screen("WITH " + ",\n".join(ctes) + "\n" + body, labels, stored)
