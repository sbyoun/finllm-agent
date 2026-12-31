"""재무 SQL 실행 전 검사.

2026-12-29 운영: 미국 배당주를 뽑으면서 financial_statements 를 기간 조건 없이 MAX(CASE WHEN account_id=… THEN value END)
로 묶어, 5년 전 영업이익률(80.5%)과 분기 배당을 "현재 값"으로 답했다. 적자 기업이 PER 12배 우량주로 나왔다.
지침만으로는 막히지 않아 실행 전에 거른다. 확실한 두 가지만 막고, 애매하면 통과시킨다.
"""
from __future__ import annotations

import re


class FinancialPeriodError(RuntimeError):
    pass


_COMMENT_RE = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
_SUBQUERY_RE = re.compile(r"\(\s*(?:SELECT|WITH)\b", re.IGNORECASE)
_SOURCE_RE = re.compile(r"\b(?:FROM|JOIN)\s+(?:\w+\.)?financial_statements\b|,\s*financial_statements\b", re.IGNORECASE)
_AGG_VALUE_RE = re.compile(
    r"\b(?:MAX|MIN|AVG|SUM|MEDIAN)\s*\(\s*(?:CASE\b(?:(?!\bEND\b).)*?\bTHEN\s+(?:\w+\.)?value\b|(?:\w+\.)?value\b)",
    re.IGNORECASE | re.DOTALL,
)
# MAX(year) 처럼 기간을 보여 주기만 하는 열은 기간 조건이 아니다.
_PERIOD_DISPLAY_RE = re.compile(r"\b(?:MAX|MIN)\s*\(\s*(?:\w+\.)?(?:year|quarter|accounting_date)\s*\)", re.IGNORECASE)
_PERIOD_RE = re.compile(r"\b(?:year|quarter|accounting_date)\b", re.IGNORECASE)

# 분기 값인 미국 주당 지표: EPS(151·152), DPS(156·11853)
_US_PER_SHARE_RE = re.compile(r"\baccount_id\s*(?:=\s*|IN\s*\([^)]*?\b)(?:151|152|156|11853)\b", re.IGNORECASE)
# 주당 지표 이름이 붙은 열과 주가를 나눌 때만 본다(종가 ÷ 과거 종가 같은 수익률 계산은 대상이 아니다).
_PER_SHARE = r"(?:\w+\.)?\w*(?:eps|dps|dividend)\w*"
_PRICE = r"(?:\w+\.)?\w*(?:close|price)\w*"
_OPEN = r"\s*/\s*(?:NULLIF\s*\(\s*)?"
_CLOSE_RATIO_RE = re.compile(rf"\b{_PER_SHARE}{_OPEN}{_PRICE}\b|\b{_PRICE}{_OPEN}{_PER_SHARE}\b", re.IGNORECASE)
_ANNUALIZED_RE = re.compile(r"\bSUM\s*\(|\*\s*4(?:\.0+)?\b(?!\.)|\b4(?:\.0+)?\s*\*", re.IGNORECASE)


def _split_blocks(sql: str) -> list[str]:
    """중첩 SELECT 를 각각 떼어 낸다. 바깥 블록에는 안쪽 서브쿼리 글자가 남지 않는다."""
    blocks: list[str] = []

    def walk(text: str) -> None:
        out: list[str] = []
        i = 0
        while True:
            m = _SUBQUERY_RE.search(text, i)
            if not m:
                out.append(text[i:])
                break
            out.append(text[i : m.start()])
            depth, j = 0, m.start()
            while j < len(text):
                if text[j] == "(":
                    depth += 1
                elif text[j] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            walk(text[m.start() + 1 : j])
            out.append(" (subquery) ")
            i = j + 1
        blocks.extend(re.split(r"\bUNION(?:\s+ALL)?\b", "".join(out), flags=re.IGNORECASE))

    walk(sql)
    return blocks


def check_financial_period(sql: str) -> None:
    text = _COMMENT_RE.sub(" ", sql or "")
    if not re.search(r"\bfinancial_statements\b", text, re.IGNORECASE):
        return
    for block in _split_blocks(text):
        if not (_SOURCE_RE.search(block) and _AGG_VALUE_RE.search(block)):
            continue
        if not _PERIOD_RE.search(_PERIOD_DISPLAY_RE.sub(" ", block)):
            raise FinancialPeriodError(
                "실행하지 않았다: financial_statements 를 기간 조건 없이 집계했다. 이러면 최근 값이 아니라 과거 전체의 최댓값·합계가 나온다. "
                "먼저 ROW_NUMBER() OVER (PARTITION BY stock_id, account_id ORDER BY year DESC, quarter DESC) AS rn 을 붙이고, "
                "이익률·자본 같은 값은 MAX(CASE WHEN account_id=… AND rn=1 THEN value END), "
                "미국 EPS·DPS·매출·이익은 SUM(CASE WHEN account_id=… AND rn<=4 THEN value END) 로 최근 4개 분기를 합친다. "
                "지침의 '미국 재무·배당 스크리닝' 패턴을 쓴다."
            )
    if _US_PER_SHARE_RE.search(text) and _CLOSE_RATIO_RE.search(text) and not _ANNUALIZED_RE.search(text):
        raise FinancialPeriodError(
            "실행하지 않았다: 미국 EPS(151·152)·DPS(156·11853)는 한 분기 값인데 주가와 바로 나눴다. PER 은 4배로 부풀고 배당수익률은 4분의 1이 된다. "
            "최근 4개 분기를 SUM(CASE WHEN account_id=… AND rn<=4 THEN value END) 으로 합친 뒤 나눈다."
        )
