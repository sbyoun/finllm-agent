"""run_backtest tool: 조건에 맞는 종목을 정기적으로 다시 골라 동일 비중으로 담았을 때의 성과.

재무 조건은 factors.py 가 발표일·최근 4개 분기 기준으로 SQL 을 만든다. 수급·가격·업종 조건만 모델이 SQL 로 쓴다.
평가는 매 거래일 종가로 한다(2026-12-28 이전에는 분기 말 값만 봐서 최대 낙폭이 실제보다 훨씬 작게 나왔다).
"""

from __future__ import annotations

import json
import math
import os
import time
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable
from urllib.request import Request, urlopen

from agent_runtime.tool.backtest.factors import METRICS, OPERATORS, Screen, ScreenError, build_screen, is_us
from agent_runtime.tool.schema import Action, Observation
from agent_runtime.tool.tool import ToolDefinition
from agent_runtime.tool.sql.oracle import OracleSQLRunner


SUPABASE_URL = os.getenv("NEXT_PUBLIC_SUPABASE_URL", "").strip()
SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()

# 재무 발표가 끝나는 달의 첫 거래일에 다시 고른다
_SCHEDULE = {
    True: {"quarterly": (3, 6, 9, 12), "semiannual": (3, 9), "annual": (3,)},
    False: {"quarterly": (4, 6, 9, 12), "semiannual": (4, 9), "annual": (4,)},
}
REBALANCE_COST = 0.003  # 다시 고를 때마다 0.3%
MAX_YEARS = 10
_WORKERS = 2  # DB 가 동시에 두 개쯤만 처리해 더 늘려도 빨라지지 않는다

SqlRunner = Callable[[str], tuple[list[str], list[dict]]]


def _supabase_post(table: str, body: dict) -> Any:
    url = f"{SUPABASE_URL}/rest/v1/{table}"
    headers = {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }
    data = json.dumps(body).encode()
    req = Request(url, data=data, headers=headers, method="POST")
    with urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


def _day(value: Any) -> date:
    return date.fromisoformat(str(value)[:10])


def _months_before(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 - months, 12)
    last = (date(y + (m == 11), (m + 1) % 12 + 1, 1) - timedelta(days=1)).day
    return date(y, m + 1, min(d.day, last))


def rebalance_days(days: list[date], start: date, *, us: bool, rebalance: str) -> list[date]:
    """시작일과, 그 뒤 정해진 달의 첫 거래일들."""
    first = days[bisect_left(days, start)]
    out = [first]
    months = range(1, 13) if rebalance == "monthly" else _SCHEDULE[us][rebalance]
    for y in range(first.year, days[-1].year + 1):
        for m in months:
            i = bisect_left(days, date(y, m, 1))
            # 마지막 거래일에 새로 사면 성과가 없으므로 넣지 않는다
            if i < len(days) - 1 and (days[i].year, days[i].month) == (y, m) and days[i] > first:
                out.append(days[i])
    return out


def _holding_prices(run: SqlRunner, ids: list[int], start: date, end: date) -> dict[int, dict[date, float]]:
    prices: dict[int, dict[date, float]] = {}
    for i in range(0, len(ids), 900):  # Oracle IN 목록 한도 1000
        _, rows = run(
            f"SELECT stock_id, \"date\" AS d, close FROM daily_prices WHERE stock_id IN ({','.join(map(str, ids[i:i + 900]))}) "
            f"AND \"date\" BETWEEN DATE '{start}' AND DATE '{end}' AND close > 0"
        )
        for r in rows:
            prices.setdefault(int(r["stock_id"]), {})[_day(r["d"])] = float(r["close"])
    return prices


def period_path(prices: dict[int, dict[date, float]], days: list[date]) -> tuple[int, list[float]]:
    """첫날 종가에 동일 비중으로 사서 그대로 들고 간 가치(첫날 1.0). 첫날 거래가 없던 종목은 사지 못한다.

    거래가 끊긴 날은 마지막 종가로 둔다(정지·상장폐지).
    """
    held = {sid: p for sid, p in prices.items() if days[0] in p}
    if not held:
        return 0, [1.0] * len(days)
    last = {sid: p[days[0]] for sid, p in held.items()}
    path = []
    for d in days:
        for sid, p in held.items():
            last[sid] = p.get(d, last[sid])
        path.append(sum(last[sid] / held[sid][days[0]] for sid in held) / len(held))
    return len(held), path


def max_drawdown(values: list[float], days: list[date]) -> tuple[float, date, date]:
    peak, peak_day = values[0], days[0]
    worst, a, b = 0.0, days[0], days[0]
    for v, d in zip(values, days):
        if v > peak:
            peak, peak_day = v, d
        if v / peak - 1 < worst:
            worst, a, b = v / peak - 1, peak_day, d
    return worst, a, b


def _cagr(total: float, days: int) -> float | None:
    # 1년이 안 되는 성과를 연율로 부풀리지 않는다
    if days < 350 or total <= -1:
        return None
    return math.pow(1 + total, 365.25 / days) - 1


def _pct(x: float | None) -> float | None:
    return None if x is None else round(x * 100, 2)


def run_backtest(
    run: SqlRunner, screen: Screen, *, universe: str, years: int, months: int, rebalance: str,
    runner_factory: Callable[[], SqlRunner] | None = None,
) -> dict:
    us = is_us(universe)
    symbol = "SPY" if us else "KS11"
    _, rows = run(f"SELECT \"date\" AS d, close FROM benchmark_daily_prices WHERE symbol = '{symbol}' AND close > 0 ORDER BY \"date\"")
    bench = {_day(r["d"]): float(r["close"]) for r in rows}
    days = sorted(bench)
    if not days:
        return {"error": "벤치마크 가격이 없습니다."}
    # 종목 종가가 지수보다 늦게 들어오는 날이 있다. 둘 다 있는 마지막 날까지만 쓴다
    _, rows = run(
        f"SELECT MAX(d.\"date\") AS d FROM daily_prices d JOIN stocks s ON s.id = d.stock_id WHERE s.country = '{'US' if us else 'KR'}' AND d.\"date\" > DATE '{days[-1]}' - 14"
    )
    if not rows or not rows[0].get("d"):
        return {"error": "최근 종가가 없어 백테스트할 수 없습니다."}
    days = [d for d in days if d <= _day(rows[0]["d"])]
    requested = _months_before(days[-1], months or years * 12)
    points = rebalance_days(days, max(requested, days[0]), us=us, rebalance=rebalance)
    spans = list(zip(points, points[1:] + [days[-1]]))

    def one(worker: SqlRunner, span: tuple[date, date]) -> tuple[int, list[float], list[date]]:
        a, b = span
        # 고르는 데는 매수 전날까지의 정보만 쓴다
        _, found = worker(screen.sql.replace("{as_of_date}", str(a - timedelta(days=1))))
        ids = sorted({int(r["stock_id"]) for r in found if r.get("stock_id") is not None})
        window = days[bisect_left(days, a):bisect_left(days, b) + 1]
        count, path = period_path(_holding_prices(worker, ids, a, b), window) if ids else (0, [1.0] * len(window))
        return count, path, window

    if runner_factory:
        def chunk(k: int) -> list:
            worker = runner_factory()
            try:
                return [(i, one(worker, spans[i])) for i in range(k, len(spans), _WORKERS)]
            finally:
                getattr(worker, "_drop", lambda: None)()
        with ThreadPoolExecutor(_WORKERS) as pool:
            done = dict(x for part in pool.map(chunk, range(_WORKERS)) for x in part)
        results = [done[i] for i in range(len(spans))]
    else:
        results = [one(run, s) for s in spans]

    # 데이터가 아직 없는 앞 구간은 뺀다(수급처럼 이력이 짧은 조건)
    skipped = next((i for i, r in enumerate(results) if r[0]), len(results))
    if skipped == len(results):
        return {"error": "모든 구간에서 조건에 맞는 종목이 없었습니다. 조건을 완화하거나, 조건에 쓴 데이터의 시작일을 확인하세요."}
    results = results[skipped:]

    value, base = 1.0, bench[results[0][2][0]]
    curve_days, curve, periods = [results[0][2][0]], [1.0], []
    for count, path, window in results:
        opened = value
        if count:
            value *= 1 - REBALANCE_COST
        for d, v in zip(window[1:], path[1:]):
            curve_days.append(d)
            curve.append(value * v)
        value = curve[-1]
        r, br = value / opened - 1, bench[window[-1]] / bench[window[0]] - 1
        periods.append({
            "period": f"{window[0]}–{window[-1]}", "return_pct": _pct(r), "benchmark_pct": _pct(br), "excess_pct": _pct(r - br),
            "holdings": count, "portfolio_value": round(value * 10000, 2), "benchmark_value": round(bench[window[-1]] / base * 10000, 2),
        })
    marks = [bench[d] / base for d in curve_days]
    span_days = (curve_days[-1] - curve_days[0]).days
    total, bench_total = curve[-1] - 1, marks[-1] - 1
    cagr, bench_cagr = _cagr(total, span_days), _cagr(bench_total, span_days)
    mdd, bench_mdd = max_drawdown(curve, curve_days), max_drawdown(marks, curve_days)
    rets = [b / a - 1 for a, b in zip(curve, curve[1:])]
    mean = sum(rets) / len(rets)
    vol = math.sqrt(sum((x - mean) ** 2 for x in rets) / max(len(rets) - 1, 1) * 252)
    active = [p["holdings"] for p in periods if p["holdings"]]
    step = max(len(curve) // 250, 1)
    keep = sorted(set(range(0, len(curve), step)) | {len(curve) - 1})
    return {
        "start": str(curve_days[0]), "end": str(curve_days[-1]), "requested_start": str(requested),
        "truncated": bool(skipped) or (curve_days[0] - requested).days > 14,
        "total_return_pct": _pct(total), "benchmark_total_return_pct": _pct(bench_total), "excess_total_pct": _pct(total - bench_total),
        "cagr_pct": _pct(cagr), "benchmark_cagr_pct": _pct(bench_cagr),
        "excess_return_pct": _pct(cagr - bench_cagr if cagr is not None and bench_cagr is not None else total - bench_total),
        "mdd_pct": _pct(mdd[0]), "mdd_from": str(mdd[1]), "mdd_to": str(mdd[2]), "benchmark_mdd_pct": _pct(bench_mdd[0]),
        "sharpe_ratio": round(cagr / vol, 2) if cagr is not None and vol > 0 else None,
        "avg_holding_count": round(sum(active) / len(active), 1), "empty_periods": len(periods) - len(active),
        "equity_curve": [{"date": str(curve_days[i]), "portfolio": round(curve[i] * 10000, 2), "benchmark": round(marks[i] * 10000, 2)} for i in keep],
        "period_returns": periods,
    }


_REBALANCE_KO = {"monthly": "매월", "quarterly": "분기마다", "semiannual": "반기마다", "annual": "매년"}
_UNIVERSE_KO = {
    "KOSPI": "코스피 보통주", "KOSDAQ": "코스닥 보통주", "KR": "코스피·코스닥 보통주", "ALL": "코스피·코스닥 보통주",
    "US": "미국 S&P 1500 종목", "SP500": "미국 S&P 1500 종목(S&P 500 만 따로 고를 수 없음)", "NASDAQ": "미국 S&P 1500 중 나스닥 상장 종목",
}


def describe(res: dict, *, universe: str, rebalance: str, labels: list[str], extra: bool) -> str:
    """답변에 옮겨 쓸 숫자와 기준. 모델이 다시 계산하거나 추측할 여지를 남기지 않는다."""
    us = is_us(universe)
    bench = "SPY(배당 포함)" if us else "코스피 지수"
    f = lambda v, unit="%": "1년 미만이라 계산하지 않음" if v is None else f"{v:+.2f}{unit}"  # noqa: E731
    basis = "연평균 차이" if res["cagr_pct"] is not None else "누적 차이"
    lines = [
        f"기간: {res['start']}–{res['end']} (마지막 거래일까지)",
        f"누적 수익률: 전략 {f(res['total_return_pct'])}, {bench} {f(res['benchmark_total_return_pct'])}, 차이 {f(res['excess_total_pct'], '%p')}",
        f"연평균 수익률(CAGR): 전략 {f(res['cagr_pct'])}, {bench} {f(res['benchmark_cagr_pct'])}" + (f", 차이 {f(res['excess_return_pct'], '%p')}" if basis == "연평균 차이" else ""),
        f"최대 낙폭(MDD, 매일 종가 기준): 전략 {res['mdd_pct']:.2f}% ({res['mdd_from']} 고점 → {res['mdd_to']} 저점), {bench} {res['benchmark_mdd_pct']:.2f}%",
        f"평균 보유 종목 수: {res['avg_holding_count']}",
        f"대상: {_UNIVERSE_KO[universe]}. 조건: {', '.join(labels) or '아래 SQL 조건'}" + (" + SQL 조건" if extra and labels else ""),
        f"방식: {_REBALANCE_KO[rebalance]} 다시 골라 동일 비중, 교체 때마다 비용 0.3%, 배당 제외. "
        + (f"재무 조건은 그날까지 발표됐을 실적만 사용({'결산 60일 뒤' if us else '사업보고서 90일·분기보고서 45일 뒤'}부터), 이익·매출은 최근 4개 분기 합" + ("" if us else ", 12월 결산 법인만") if labels else "매수 전날까지의 데이터만 사용"),
    ]
    if res["truncated"]:
        lines.append(f"주의: 요청한 시작일은 {res['requested_start']} 이지만 데이터가 있는 {res['start']} 부터 계산했다. 이 사실을 답변에 밝힐 것.")
    if res["empty_periods"]:
        lines.append(f"주의: 조건에 맞는 종목이 없어 현금으로 둔 구간이 {res['empty_periods']}개 있다.")
    if any(x.startswith("시가총액") for x in labels):
        lines.append("한계: 과거 시가총액은 지금의 상장주식수로 어림한 값이다.")
    if not us:
        lines.append("한계: 상장폐지 종목 일부는 시장 구분이 없어 빠져 있으므로 실제보다 좋게 나올 수 있다.")
    return "\n".join(lines)


@dataclass(slots=True)
class RunBacktestAction(Action):
    strategy_name: str = ""
    conditions: list = field(default_factory=list)
    rank_by: list = field(default_factory=list)
    top_n: int | None = None
    screening_sql: str = ""
    universe: str = "KOSPI"
    years: int = 5
    rebalance: str = "quarterly"
    months: int = 0

    def to_arguments_json(self) -> str:
        d: dict[str, Any] = {"strategy_name": self.strategy_name, "universe": self.universe, "years": self.years, "rebalance": self.rebalance}
        for key in ("conditions", "rank_by", "top_n", "screening_sql", "months"):
            if getattr(self, key):
                d[key] = getattr(self, key)
        return json.dumps(d, ensure_ascii=False)


@dataclass(slots=True)
class RunBacktestObservation(Observation):
    success: bool = False
    summary: str = ""
    details: str = ""
    cagr_pct: float | None = None
    mdd_pct: float = 0.0
    total_return_pct: float = 0.0
    excess_return_pct: float | None = None
    period_count: int = 0
    columns: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    row_count: int = 0

    def to_text(self) -> str:
        if not self.success:
            return f"Backtest failed: {self.summary}"
        return (
            "백테스트 완료. 아래 숫자와 기준을 그대로 쓴다(직접 다시 계산하거나 반올림을 바꾸지 않는다).\n"
            f"{self.details}\n"
            "시작일·종료일은 표 위 문장에 쓴다. 표는 누적 수익률, 연평균, 최대 낙폭을 전략·지수·차이 열로 넣는 보통 마크다운 표로 쓴다(칸 합치기·LaTeX 금지). 차이를 쓸 때는 누적인지 연평균인지 적는다. "
            "'안정적', '방어력이 좋다' 같은 위험 해석은 최대 낙폭이 지수보다 작을 때만, 두 숫자를 함께 적고 쓴다. "
            "대상·조건·방식·한계를 한두 줄로 밝힌다. 과거 수익률이 미래 수익률을 보장하지 않습니다.\n"
            "포워드 테스트로 이어 갈 때는 strategy_type='sql' 로 부르고 screening_sql 은 비운다(이 백테스트의 선정 규칙이 자동으로 쓰인다)."
        )


def _execute(action: RunBacktestAction, conversation: Any) -> RunBacktestObservation:
    started = time.time()
    state = conversation.state
    universe = (action.universe or "KOSPI").strip().upper()
    rebalance = action.rebalance if action.rebalance in _REBALANCE_KO else "quarterly"
    months = max(int(action.months or 0), 0)
    years = min(max(int(action.years or 5), 1), MAX_YEARS)
    months = min(months, MAX_YEARS * 12)
    try:
        screen = build_screen(universe=universe, conditions=action.conditions, rank_by=action.rank_by, top_n=action.top_n, screening_sql=action.screening_sql or "")
        runner = OracleSQLRunner()
        res = run_backtest(runner, screen, universe=universe, years=years, months=months, rebalance=rebalance, runner_factory=OracleSQLRunner)
    except ScreenError as exc:
        return RunBacktestObservation(success=False, summary=str(exc))
    except Exception as exc:  # noqa: BLE001
        # 예전에는 SQL 오류를 '종목 0개'로 삼켜 0% 수익률로 답했다. 오류로 돌려준다
        return RunBacktestObservation(success=False, summary=f"SQL 오류: {str(exc)[:500]}")
    if "error" in res:
        return RunBacktestObservation(success=False, summary=res["error"])

    details = describe(res, universe=universe, rebalance=rebalance, labels=screen.labels, extra=bool((action.screening_sql or "").strip()))
    # 포워드 테스트가 이 규칙을 그대로 잇는다. 긴 SQL 을 모델이 베껴 쓰게 하지 않는다
    state.set_agent_state("last_backtest", {"strategy_name": action.strategy_name, "screening_sql": screen.sql, "universe": universe})
    user_id = state.get_agent_state("user_id")
    if user_id and SUPABASE_URL and SUPABASE_SERVICE_KEY:
        try:
            _supabase_post("backtest_results", {
                "user_id": user_id,
                "session_id": state.get_agent_state("session_id"),
                "strategy_name": action.strategy_name,
                "strategy_description": screen.sql,
                "conditions": screen.conditions,
                "universe": universe,
                "rebalance_period": rebalance,
                "backtest_years": max(round(months / 12), 1) if months else years,  # 정수 칸. 정확한 기간은 result_summary
                **{key: res[key] for key in (
                    "cagr_pct", "mdd_pct", "sharpe_ratio", "total_return_pct", "benchmark_cagr_pct",
                    "excess_return_pct", "avg_holding_count", "equity_curve", "period_returns",
                )},
                "result_summary": details,
                "status": "completed",
                "elapsed_ms": int((time.time() - started) * 1000),
            })
        except Exception as exc:  # noqa: BLE001
            print(f"[backtest] 결과 저장 실패: {exc}", flush=True)

    rows = res["period_returns"]
    return RunBacktestObservation(
        success=True,
        summary=f"{action.strategy_name}: {res['start']}–{res['end']}, {_UNIVERSE_KO[universe]}, {_REBALANCE_KO[rebalance]} 다시 고름. 과거 수익률이 미래 수익률을 보장하지 않습니다.",
        details=details,
        cagr_pct=res["cagr_pct"],
        mdd_pct=res["mdd_pct"],
        total_return_pct=res["total_return_pct"],
        excess_return_pct=res["excess_return_pct"],
        period_count=len(rows),
        columns=list(rows[0]),
        rows=rows,
        row_count=len(rows),
    )


@dataclass(slots=True)
class RunBacktestTool(ToolDefinition):
    def schema(self) -> dict:
        metric = {"type": "string", "enum": list(METRICS)}
        return {
            "type": "object",
            "properties": {
                "strategy_name": {
                    "type": "string",
                    "description": "Name for this strategy (e.g. '저PER 고ROE 전략')",
                },
                "conditions": {
                    "type": "array",
                    "description": (
                        "Financial/valuation filters, ANDed. The engine applies publication lag and trailing-4-quarter sums. "
                        "Pass ONLY what the user stated, with the user's numbers; NEVER invent filters. "
                        + "; ".join(f"{k}={name}: {desc}" for k, (name, desc) in METRICS.items())
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "metric": metric,
                            "operator": {"type": "string", "enum": list(OPERATORS)},
                            "value": {"type": "number", "description": "percent metrics use percent units (15 = 15%)"},
                            "value2": {"type": "number", "description": "upper bound, only for between"},
                        },
                        "required": ["metric", "operator", "value"],
                    },
                },
                "rank_by": {
                    "type": "array",
                    "description": "Use with top_n when the user asks for the top/bottom N by a metric. Several metrics = sum of ranks.",
                    "items": {
                        "type": "object",
                        "properties": {"metric": metric, "direction": {"type": "string", "enum": ["asc", "desc"], "description": "asc = lowest first"}},
                        "required": ["metric", "direction"],
                    },
                },
                "top_n": {"type": "integer", "description": "Number of stocks to hold, with rank_by."},
                "screening_sql": {
                    "type": "string",
                    "description": (
                        "ONLY for non-financial conditions (수급, 공매도, 가격·모멘텀, 업종). Oracle SQL returning 'stock_id', combined (AND) with conditions. "
                        "Must bound every date with TO_DATE('{as_of_date}','YYYY-MM-DD') (the day before purchase). "
                        "financial_statements is rejected; put financial filters in conditions."
                    ),
                },
                "universe": {
                    "type": "string",
                    "enum": ["KOSPI", "KOSDAQ", "KR", "US", "NASDAQ"],
                    "description": "KOSPI when the user names no market. KR = KOSPI+KOSDAQ. US = S&P 1500 constituents. Benchmark: KR→KOSPI index, US→SPY.",
                },
                "years": {
                    "type": "integer",
                    "description": "Years back from the last trading day (default: 5, max: 10). Ignored when months is set.",
                },
                "months": {
                    "type": "integer",
                    "description": "Use for sub-year periods (e.g. 3 for 3개월), usually with rebalance='monthly'. When set, years is ignored.",
                },
                "rebalance": {
                    "type": "string",
                    "enum": ["monthly", "quarterly", "semiannual", "annual"],
                    "description": "monthly for flow/sentiment conditions. quarterly for financial conditions or mixed.",
                },
            },
            "required": ["strategy_name"],
        }


def make_run_backtest_tool() -> RunBacktestTool:
    return RunBacktestTool(
        name="run_backtest",
        description=(
            "Run a historical backtest. Put PER/PBR/ROE/margins/growth/debt/market-cap filters in conditions or rank_by, everything else in screening_sql. "
            "Only call when user explicitly requests a backtest — for condition/result questions, answer from session context. "
            "If a condition cannot be backtested (unsupported metric or insufficient data), do not substitute it; say it was excluded and why. "
            "Always include: 과거 수익률이 미래 수익률을 보장하지 않습니다."
        ),
        action_type=RunBacktestAction,
        observation_type=RunBacktestObservation,
        executor=_execute,
    )
