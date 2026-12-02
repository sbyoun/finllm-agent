"""save_portfolio tool: 대화에서 들은 보유 종목을 사용자 계정에 저장한다.

배경(2026-12-01 운영 대화): 한 사용자가 이틀 동안 보유 종목·수량을 다섯 번 다시 타이핑했다.
'보유 종목 관리' 화면과 get_portfolio 는 있었지만, 대화 중에 저장할 방법이 없었다.

- 종목은 DB(stocks)로 확인한다. 이름이 모호하거나 없는 종목은 저장하지 않고 unresolved 로 돌려준다.
- 수량이 모두 있으면 최근 종가로 평가해 비중(weight, %)을 계산한다.
- mode='merge'(기본)는 준 종목만 추가·갱신, 'replace' 는 보유 종목 전체를 준 목록으로 바꾼다.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID

from agent_runtime.env import require_env
from agent_runtime.tool.schema import Action, Observation
from agent_runtime.tool.tool import ToolDefinition

_TICKER_RE = re.compile(r"^[0-9A-Z]{6}$")
MAX_HOLDINGS = 50

SqlRunner = Callable[[str], tuple[list[str], list[dict]]]


@dataclass(slots=True)
class SavePortfolioAction(Action):
    holdings: list[dict[str, Any]] = field(default_factory=list)
    mode: str = "merge"


@dataclass(slots=True)
class SavePortfolioObservation(Observation):
    success: bool = False
    message: str = ""
    saved: list[dict[str, Any]] = field(default_factory=list)
    unresolved: list[dict[str, Any]] = field(default_factory=list)
    total_count: int = 0

    def to_text(self) -> str:
        return "\n".join(
            [
                f"success={self.success}",
                f"message={self.message}",
                f"saved={self.saved}",
                f"unresolved={self.unresolved}",
                f"total_count={self.total_count}",
            ]
        )


def _norm_name(value: str) -> str:
    return re.sub(r"\s+", "", value).upper()


def _to_number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(str(value).replace(",", ""))
    except ValueError:
        return None
    return number if number > 0 else None


def resolve_holdings(holdings: list[dict[str, Any]], runner: SqlRunner) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """입력 종목을 DB 로 확인한다. (resolved, unresolved) 를 돌려준다."""
    wanted_tickers: set[str] = set()
    wanted_names: set[str] = set()
    for item in holdings:
        ticker = str(item.get("ticker") or "").strip().upper()
        name = str(item.get("name") or "").strip()
        if _TICKER_RE.match(ticker):
            wanted_tickers.add(ticker)
        elif name:
            wanted_names.add(_norm_name(name))

    by_ticker: dict[str, dict] = {}
    by_name: dict[str, list[dict]] = {}
    if wanted_tickers or wanted_names:
        conditions = []
        if wanted_tickers:
            conditions.append("s.ticker IN (" + ", ".join(f"'{t}'" for t in sorted(wanted_tickers)) + ")")
        if wanted_names:
            safe = [n.replace("'", "''") for n in sorted(wanted_names)]
            conditions.append("REPLACE(UPPER(s.name), ' ', '') IN (" + ", ".join(f"'{n}'" for n in safe) + ")")
        sql = (
            "SELECT s.ticker, s.name, "
            '(SELECT p.close FROM daily_prices p WHERE p.stock_id = s.id ORDER BY p."date" DESC FETCH FIRST 1 ROW ONLY) AS close '
            "FROM stocks s WHERE s.country = 'KR' AND s.delisted_at IS NULL AND (" + " OR ".join(conditions) + ")"
        )
        _, rows = runner(sql)
        for row in rows:
            by_ticker[str(row["ticker"])] = row
            by_name.setdefault(_norm_name(str(row["name"])), []).append(row)

    resolved: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in holdings:
        ticker = str(item.get("ticker") or "").strip().upper()
        name = str(item.get("name") or "").strip()
        row: dict | None = None
        if _TICKER_RE.match(ticker):
            row = by_ticker.get(ticker)
        elif name:
            matches = by_name.get(_norm_name(name), [])
            if len(matches) == 1:
                row = matches[0]
        if row is None:
            unresolved.append({"ticker": ticker, "name": name, "reason": "종목을 찾지 못했습니다(이름이 다르거나 여러 종목과 겹칩니다). 정확한 종목명이나 6자리 코드를 확인하세요."})
            continue
        if row["ticker"] in seen:
            continue
        seen.add(str(row["ticker"]))
        resolved.append(
            {
                "ticker": str(row["ticker"]),
                "name": str(row["name"]),
                "quantity": _to_number(item.get("quantity")),
                "avg_price": _to_number(item.get("avg_price")),
                "weight": _to_number(item.get("weight")),
                "close": _to_number(row.get("close")),
            }
        )
    return resolved, unresolved


def apply_weights(rows: list[dict[str, Any]]) -> None:
    """수량과 종가가 모두 있으면 평가금액 비중(%)으로 weight 를 채운다. 아니면 준 weight 를 쓰고 없으면 0."""
    if rows and all(r.get("quantity") and r.get("close") for r in rows):
        total = sum(float(r["quantity"]) * float(r["close"]) for r in rows)
        for r in rows:
            r["weight"] = round(float(r["quantity"]) * float(r["close"]) / total * 100, 2) if total > 0 else 0
        return
    for r in rows:
        r["weight"] = round(float(r["weight"]), 2) if r.get("weight") else 0


def _supabase(path: str, *, method: str = "GET", body: Any = None, prefer: str = "") -> Any:
    base_url = require_env("NEXT_PUBLIC_SUPABASE_URL").rstrip("/")
    key = require_env("SUPABASE_SERVICE_ROLE_KEY")
    headers = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"}
    if prefer:
        headers["Prefer"] = prefer
    request = Request(f"{base_url}/rest/v1/{path}", data=json.dumps(body).encode() if body is not None else None, headers=headers, method=method)
    with urlopen(request, timeout=20) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def make_save_portfolio_tool(runner: SqlRunner) -> "SavePortfolioTool":
    def _execute(action: SavePortfolioAction, conversation: object | None = None) -> SavePortfolioObservation:
        state = getattr(conversation, "state", None)
        user_id = str(state.get_agent_state("user_id", "") or "").strip() if state is not None else ""
        try:
            UUID(user_id)
        except ValueError:
            return SavePortfolioObservation(content=[], success=False, message="로그인(게스트 포함) 세션을 확인하지 못해 저장하지 못했습니다.")

        holdings = [h for h in (action.holdings or []) if isinstance(h, dict)][:MAX_HOLDINGS]
        mode = "replace" if str(action.mode).strip().lower() == "replace" else "merge"
        if not holdings and mode != "replace":
            return SavePortfolioObservation(content=[], success=False, message="저장할 종목이 없습니다.")

        try:
            resolved, unresolved = resolve_holdings(holdings, runner)
        except Exception as exc:  # noqa: BLE001
            return SavePortfolioObservation(content=[], success=False, message=f"종목 확인 중 오류가 났습니다: {exc}")
        if holdings and not resolved:
            return SavePortfolioObservation(content=[], success=False, message="확인된 종목이 없어 저장하지 않았습니다.", unresolved=unresolved)

        try:
            existing = _supabase("portfolio_holdings?" + urlencode({"select": "ticker,name,weight,quantity,avg_price,position_order,created_at", "user_id": f"eq.{user_id}", "order": "position_order.asc"})) or []
            by_ticker = {str(r["ticker"]): r for r in existing}
            if mode == "replace":
                final = resolved
            else:
                merged = {t: {"ticker": t, "name": r["name"], "quantity": _to_number(r.get("quantity")), "avg_price": _to_number(r.get("avg_price")), "weight": _to_number(r.get("weight")), "close": None} for t, r in by_ticker.items()}
                for r in resolved:
                    prev = merged.get(r["ticker"], {})
                    merged[r["ticker"]] = {**prev, **{k: v for k, v in r.items() if v is not None or k not in prev}}
                final = list(merged.values())
                # 기존 종목의 종가를 채워 비중을 다시 계산할 수 있게 한다
                missing = [r for r in final if not r.get("close")]
                if missing:
                    extra, _ = resolve_holdings([{"ticker": r["ticker"]} for r in missing], runner)
                    close_by = {r["ticker"]: r["close"] for r in extra}
                    for r in final:
                        r["close"] = r.get("close") or close_by.get(r["ticker"])
            apply_weights(final)

            now = datetime.now(timezone.utc).isoformat()
            rows = [
                {
                    "user_id": user_id,
                    "ticker": r["ticker"],
                    "name": r["name"],
                    "weight": r.get("weight") or 0,
                    "quantity": r.get("quantity"),
                    "avg_price": r.get("avg_price"),
                    "position_order": index,
                    "created_at": (by_ticker.get(r["ticker"]) or {}).get("created_at") or now,
                }
                for index, r in enumerate(final)
            ]
            if mode == "replace":
                _supabase("portfolio_holdings?" + urlencode({"user_id": f"eq.{user_id}"}), method="DELETE")
            if rows:
                _supabase("portfolio_holdings?on_conflict=user_id,ticker", method="POST", body=rows, prefer="resolution=merge-duplicates,return=minimal")
        except HTTPError as exc:
            return SavePortfolioObservation(content=[], success=False, message=f"저장에 실패했습니다: HTTP {exc.code} {exc.read().decode('utf-8', errors='replace')[:200]}")
        except Exception as exc:  # noqa: BLE001
            return SavePortfolioObservation(content=[], success=False, message=f"저장에 실패했습니다: {exc}")

        saved = [{"ticker": r["ticker"], "name": r["name"], "quantity": r.get("quantity"), "avg_price": r.get("avg_price"), "weight": r.get("weight")} for r in final]
        # 같은 대화에서 "이미 불러온 보유 종목" 요약이 저장 전 내용으로 남지 않게 맞춘다
        if state is not None:
            state.set_agent_state("portfolio_state", {"loaded": True, "row_count": len(saved), "tickers": [r["ticker"] for r in saved]})
        note = f" 확인하지 못한 종목 {len(unresolved)}개는 저장하지 않았습니다." if unresolved else ""
        return SavePortfolioObservation(
            content=[],
            success=True,
            message=f"보유 종목 {len(saved)}개를 저장했습니다.{note} 왼쪽 메뉴 '보유 종목 관리'에서 보고 고칠 수 있습니다.",
            saved=saved,
            unresolved=unresolved,
            total_count=len(saved),
        )

    return SavePortfolioTool(
        name="save_portfolio",
        description=(
            "Save the user's stock holdings to their account so they do not have to retype them in later conversations. "
            "Use ONLY after the user has agreed to save (or explicitly asked to save/update holdings). "
            "Pass each holding with a Korean stock/ETF name or 6-character ticker, plus quantity (shares) and avg_price (KRW) when the user stated them. "
            "mode='merge' (default) adds/updates the given holdings and keeps the rest; mode='replace' makes the given list the entire portfolio (use when the user gives their full current holdings or says they sold everything else). "
            "To remove sold positions, call with mode='replace' and the remaining holdings. "
            "The tool validates tickers against the database and returns unresolved names instead of guessing; tell the user which ones were not saved."
        ),
        action_type=SavePortfolioAction,
        observation_type=SavePortfolioObservation,
        executor=_execute,
    )


class SavePortfolioTool(ToolDefinition):
    def schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "holdings": {
                    "type": "array",
                    "description": "Holdings to save.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "ticker": {"type": "string", "description": "6-character KRX ticker if known (e.g. 005930)."},
                            "name": {"type": "string", "description": "Stock or ETF name as the user said it (e.g. 한미사이언스)."},
                            "quantity": {"type": "number", "description": "Number of shares held, if the user stated it."},
                            "avg_price": {"type": "number", "description": "Average purchase price in KRW, if the user stated it."},
                            "weight": {"type": "number", "description": "Portfolio weight in percent, only when the user gave weights instead of quantities."},
                        },
                    },
                },
                "mode": {"type": "string", "enum": ["merge", "replace"], "description": "merge (default) or replace."},
            },
            "required": ["holdings"],
        }
