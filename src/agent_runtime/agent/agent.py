from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from agent_runtime.context.view import View
from agent_runtime.agent.base import AgentBase
from agent_runtime.conversation.local_conversation import LocalConversation
from agent_runtime.conversation.state import ConversationExecutionStatus
from agent_runtime.event.action import ActionEvent
from agent_runtime.event.message import MessageEvent, SystemPromptEvent
from agent_runtime.event.observation import AgentErrorEvent, ObservationEvent
from agent_runtime.llm.client import LLMToolCall, Message
from agent_runtime.prompt.builder import current_time_context
from agent_runtime.tool.news.search_news import SearchNewsAction, SearchNewsObservation
from agent_runtime.tool.portfolio.get_portfolio import GetPortfolioObservation
from agent_runtime.tool.backtest.run_backtest import RunBacktestObservation
from agent_runtime.tool.sql.run_sql import RunSQLAction, RunSQLObservation


_TOOL_MARKER_RE = re.compile(r"^\s*\(이전 턴에 [\w.\-]+ 도구를 실행했습니다\)\s*$", re.MULTILINE)


def _strip_tool_markers(text: str) -> str:
    """대화 기록용 내부 표시 줄을 답변에서 지운다."""
    return _TOOL_MARKER_RE.sub("", text).strip()


def _tool_call_key(tool_call: LLMToolCall) -> str:
    args_raw = tool_call.arguments or "{}"
    if tool_call.name == "run_sql":
        # SQL은 공백/개행/대소문자만 다른 사실상 동일한 쿼리가 루프 발생 원인.
        # 정규화된 키로 3회 반복을 동일 쿼리로 취급해 차단한다.
        try:
            parsed = json.loads(args_raw)
            sql = str(parsed.get("sql") or "")
            normalized = " ".join(sql.lower().split())
            return f"run_sql:{normalized}"
        except Exception:
            pass
    return f"{tool_call.name}:{args_raw}"


@dataclass(slots=True)
class Agent(AgentBase):
    _initialized: bool = False
    _tool_call_counts: dict = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self._tool_call_counts = {}

    def _extract_text_tool_calls(self, message: Message) -> Message:
        content = message.content or ""
        if "TOOL_CALL[" not in content:
            return message

        tool_calls = list(message.tool_calls)
        decoder = json.JSONDecoder()
        remaining_parts: list[str] = []
        cursor = 0

        while cursor < len(content):
            marker_index = content.find("TOOL_CALL[", cursor)
            if marker_index < 0:
                remaining_parts.append(content[cursor:])
                break

            remaining_parts.append(content[cursor:marker_index])

            name_end = content.find("]", marker_index + len("TOOL_CALL["))
            if name_end < 0:
                remaining_parts.append(content[marker_index:])
                break

            tool_name = content[marker_index + len("TOOL_CALL[") : name_end].strip()
            args_start = name_end + 1
            while args_start < len(content) and content[args_start].isspace():
                args_start += 1

            if args_start >= len(content) or content[args_start] != "{":
                remaining_parts.append(content[marker_index : name_end + 1])
                cursor = name_end + 1
                continue

            try:
                parsed_args, json_end = decoder.raw_decode(content[args_start:])
            except json.JSONDecodeError:
                remaining_parts.append(content[marker_index:])
                break

            tool_calls.append(
                LLMToolCall(
                    name=tool_name,
                    arguments=json.dumps(parsed_args, ensure_ascii=False),
                )
            )
            cursor = args_start + json_end

        cleaned_content = "".join(remaining_parts).strip()
        return Message(
            role=message.role,
            content=cleaned_content,
            tool_calls=tool_calls,
        )

    def _truncate_text(self, value: str, limit: int = 240) -> str:
        text = value.strip()
        if len(text) <= limit:
            return text
        return text[: limit - 3].rstrip() + "..."

    def _safe_json(self, value: Any, *, limit: int = 320) -> str:
        try:
            rendered = json.dumps(value, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            rendered = str(value)
        return self._truncate_text(rendered, limit=limit)

    def _append_recent_tool_history(
        self,
        conversation: LocalConversation,
        *,
        tool_name: str,
        summary: dict[str, Any],
    ) -> None:
        state = conversation.state
        history = list(state.get_agent_state("recent_tool_history", []))
        history.append(summary)
        state.set_agent_state("recent_tool_history", history[-12:])

    def _observation_summary(
        self,
        *,
        tool_name: str,
        action: object,
        observation: object,
    ) -> dict[str, Any]:
        summary: dict[str, Any] = {"tool": tool_name}

        if isinstance(action, RunSQLAction):
            summary["sql"] = action.sql
            if action.title:
                summary["title"] = action.title
        elif isinstance(action, SearchNewsAction):
            summary["query"] = action.query

        if isinstance(observation, RunSQLObservation):
            summary["row_count"] = observation.row_count
            summary["columns"] = observation.columns
        elif isinstance(observation, SearchNewsObservation):
            summary["row_count"] = len(observation.rows)
            summary["preview_rows"] = observation.rows[:3]
        elif isinstance(observation, RunBacktestObservation):
            summary["success"] = observation.success
            summary["cagr_pct"] = observation.cagr_pct
            summary["mdd_pct"] = observation.mdd_pct
            summary["total_return_pct"] = observation.total_return_pct
            summary["excess_return_pct"] = observation.excess_return_pct
            if hasattr(action, "strategy_name"):
                summary["strategy_name"] = action.strategy_name
            if hasattr(action, "screening_sql"):
                summary["screening_sql"] = action.screening_sql
            for key in ("conditions", "rank_by", "top_n"):
                if getattr(action, key, None):
                    summary[key] = getattr(action, key)
            if getattr(observation, "details", ""):
                summary["details"] = observation.details
            if hasattr(action, "months") and action.months > 0:
                summary["months"] = action.months
            elif hasattr(action, "years"):
                summary["years"] = action.years
        elif isinstance(observation, GetPortfolioObservation):
            summary["row_count"] = len(observation.rows)
            summary["rows"] = observation.rows[:10]
        else:
            rows = getattr(observation, "rows", None)
            if isinstance(rows, list):
                summary["row_count"] = len(rows)
                summary["rows"] = rows[:10]

        return summary

    def _state_context(self, conversation: LocalConversation) -> str:
        agent_state = conversation.state.agent_state
        if not agent_state:
            return ""
        lines = [
            "",
            "",
            "## This Session's Accumulated Context",
            "",
            "Use the accumulated context from this session before deciding to call a tool again.",
        ]

        portfolio_state = agent_state.get("portfolio_state")
        if isinstance(portfolio_state, dict) and portfolio_state.get("loaded"):
            tickers = portfolio_state.get("tickers") or []
            row_count = portfolio_state.get("row_count")
            ticker_text = ", ".join(str(ticker) for ticker in tickers[:10]) if isinstance(tickers, list) else ""
            lines.append(f"- Portfolio already loaded: {row_count} holdings" + (f" [{ticker_text}]" if ticker_text else ""))

        loaded_skills = agent_state.get("loaded_skills")
        if isinstance(loaded_skills, list) and loaded_skills:
            lines.append(f"- Loaded skills: {', '.join(str(skill) for skill in loaded_skills[:10])}")

        last_sql = agent_state.get("last_successful_sql")
        if isinstance(last_sql, dict) and last_sql:
            columns = last_sql.get("columns") or []
            rows_preview = last_sql.get("rows_preview") or []
            title = str(last_sql.get("title") or "SQL Result")
            lines.append(f"- Last SQL result: {title}")
            if isinstance(columns, list) and columns:
                lines.append(f"  columns: {', '.join(str(column) for column in columns[:12])}")
            if isinstance(rows_preview, list) and rows_preview:
                lines.append(f"  preview: {self._safe_json(rows_preview[:3])}")

        previous_result = agent_state.get("previousResult")
        if isinstance(previous_result, dict):
            summary = str(previous_result.get("summary") or "").strip()
            if summary:
                lines.append(f"- Previous result summary: {self._truncate_text(summary, limit=800)}")

        recent_tool_history = agent_state.get("recent_tool_history")
        if isinstance(recent_tool_history, list) and recent_tool_history:
            lines.append("")
            lines.append("### Previous tool calls (reuse successful queries, do NOT repeat failed ones)")
            for item in recent_tool_history[-6:]:
                if not isinstance(item, dict):
                    continue
                tool = str(item.get("tool") or "").strip()
                if not tool:
                    continue
                row_count = item.get("row_count", "")
                sql = str(item.get("sql") or "").strip()
                title = str(item.get("title") or "").strip()
                label = title if title else tool
                if tool == "run_sql" and sql:
                    sql_oneline = " ".join(sql.split())[:200]
                    status = "EMPTY" if row_count == 0 else f"{row_count} rows"
                    lines.append(f"- [{label}] {status}, sql: {sql_oneline}")
                elif tool == "run_backtest" and item.get("success"):
                    bt_name = item.get("strategy_name") or "backtest"
                    period = f"{item['months']}개월" if item.get("months") else f"{item.get('years', '?')}년"
                    bt_sql = " ".join(str(item.get("screening_sql") or "").split())[:200]
                    lines.append(
                        f"- [BACKTEST EXECUTED: {bt_name}] {period}, "
                        f"CAGR={item.get('cagr_pct')}%, MDD={item.get('mdd_pct')}%, "
                        f"excess={item.get('excess_return_pct')}%p"
                    )
                    picked = {k: item[k] for k in ("conditions", "rank_by", "top_n") if item.get(k)}
                    if picked:
                        lines.append(f"  rules: {self._safe_json(picked)}")
                    if item.get("details"):
                        lines.append("  " + str(item["details"])[:900].replace("\n", "\n  "))
                    if bt_sql:
                        lines.append(f"  screening_sql: {bt_sql}")
                elif row_count != "":
                    lines.append(f"- [{label}] row_count={row_count}")
                else:
                    lines.append(f"- [{label}]")

        lines.extend(
            [
                "",
                "IMPORTANT: Adapt from successful queries above (row_count > 0). Never repeat a query pattern that returned EMPTY.",
            ]
        )
        return "\n".join(lines)

    def _remember_observation(
        self,
        conversation: LocalConversation,
        *,
        tool_name: str,
        action: object,
        observation: object,
    ) -> None:
        state = conversation.state
        observation_summary = self._observation_summary(
            tool_name=tool_name,
            action=action,
            observation=observation,
        )
        state.set_agent_state("last_tool_result", observation_summary)
        self._append_recent_tool_history(
            conversation,
            tool_name=tool_name,
            summary=observation_summary,
        )

        if (
            tool_name == "run_sql"
            and isinstance(action, RunSQLAction)
            and isinstance(observation, RunSQLObservation)
            and observation.row_count > 0
        ):
            state.set_agent_state(
                "last_successful_sql",
                {
                    "title": action.title or "SQL Result",
                    "sql": action.sql,
                    "row_count": observation.row_count,
                    "columns": observation.columns,
                    "rows_preview": observation.rows[:10],
                },
            )
            return

        if tool_name == "search_news" and isinstance(action, SearchNewsAction) and isinstance(observation, SearchNewsObservation):
            state.set_agent_state(
                "last_news_result",
                {
                    "query": action.query,
                    "row_count": len(observation.rows),
                },
            )
            return

        if tool_name == "get_portfolio" and isinstance(observation, GetPortfolioObservation):
            rows = observation.rows[:20]
            state.set_agent_state(
                "portfolio_state",
                {
                    "loaded": True,
                    "row_count": len(observation.rows),
                    "rows": rows,
                    "tickers": [str(row.get("ticker", "")) for row in rows if row.get("ticker")],
                },
            )
            return

    def _remember_error(
        self,
        conversation: LocalConversation,
        *,
        tool_name: str,
        error: str,
    ) -> None:
        error_summary = {
            "tool": tool_name,
            "error": error,
        }
        conversation.state.set_agent_state(
            "last_error",
            error_summary,
        )
        self._append_recent_tool_history(
            conversation,
            tool_name=tool_name,
            summary=error_summary,
        )

    def _init_state(self, conversation: LocalConversation) -> None:
        if self._initialized:
            return
        conversation.state.event_log.append(
            SystemPromptEvent(
                system_prompt=self.system_prompt,
                dynamic_context=self.resolved_dynamic_context(),
                tools=[tool.as_llm_tool() for tool in self.tools],
            )
        )
        self._initialized = True

    def step(self, conversation: LocalConversation) -> None:
        self._init_state(conversation)
        view = View.from_events(list(conversation.state.event_log))
        if self.condenser is not None:
            condensation = self.condenser.condense(view)
            if condensation is not None:
                conversation.state.event_log.append(condensation)
                return
            view = View.from_events(list(conversation.state.event_log))
        messages = view.to_messages()

        # Build system message: schema → state_context → system_prompt (rules last for recency)
        agent_state = conversation.state.agent_state
        has_tool_history = bool(agent_state.get("recent_tool_history"))
        use_compact = has_tool_history and bool(self.skill_files_compact)
        schema_ctx = "" if self.schema_in_system else (self.resolved_dynamic_context(compact=use_compact) or "")
        state_ctx = self._state_context(conversation) or ""

        # system은 static self.system_prompt만 — prompt cache prefix 매칭용.
        # 동적 컨텍스트(schema/state)는 맨 끝 user 메시지로 분리해서 <context> 태그로 감싼다.
        # 맨 끝에 둬야 앞쪽 message history가 전부 static prefix가 되어 캐시 hit 가능.
        messages.insert(0, {"role": "system", "content": self.system_prompt})
        # 현재 시각은 시스템 프롬프트가 아니라 여기(맨 끝)에 — 시스템 프롬프트를 캐시 가능한 고정 접두로 유지
        dynamic_ctx = "\n\n".join(p for p in [schema_ctx, state_ctx, current_time_context()] if p)
        if dynamic_ctx:
            messages.append(
                {
                    "role": "user",
                    "content": f"<context>\n{dynamic_ctx}\n</context>",
                }
            )

        llm_tools = [tool.as_llm_tool() for tool in self.tools]
        llm_response = self.llm.completion(messages=messages, tools=llm_tools)
        message = self._extract_text_tool_calls(llm_response.message)

        # 모델이 대화 기록 속 내부 표시 "(이전 턴에 … 도구를 실행했습니다)"(llm/gemini.py 가 지난 도구 호출을
        # 산문으로 남긴 것)를 답변 자리에 따라 쓰는 경우가 있다(2026-11-19 운영: 답이 이 한 줄뿐이었다).
        # 표시 줄은 항상 지우고, 지우고 나서 남는 게 없으면 도구를 부르려던 것이므로 도구를 준 채 한 번 더 받는다.
        if not message.tool_calls and _strip_tool_markers(message.content or "") != (message.content or "").strip():
            cleaned = _strip_tool_markers(message.content or "")
            if not cleaned:
                llm_response = self.llm.completion(messages=messages, tools=llm_tools)
                message = self._extract_text_tool_calls(llm_response.message)
                cleaned = _strip_tool_markers(message.content or "")
            message.content = cleaned

        # Retry once on empty or incomplete response
        content_text = (message.content or "").strip()
        should_retry = (
            not message.tool_calls
            and (
                not content_text  # completely empty
                or (len(content_text) < 80 and "TOOL_CALL[" in content_text)  # failed text tool call
            )
        )
        if should_retry:
            # Retry without tools to force a text answer (handles Gemini MALFORMED_FUNCTION_CALL).
            # 같은 입력을 그대로 다시 보내면 또 빈 답이 오는 경우가 있었다(2026-12-02: 조회 결과 0행 뒤 빈 답 →
            # "우측 데이터 패널에서 확인해 주세요" 대체 문구). 무엇을 써야 하는지 한 줄로 짚어 준다.
            nudge = {
                "role": "user",
                "content": (
                    "<context>\n지금까지의 도구 결과로 최종 답변을 한국어로 작성하세요. 도구는 더 호출하지 않습니다. "
                    "조회 결과가 0행이었던 항목은 무엇이 없었는지(예: '이 종목은 증권사 추정치가 없습니다') 밝히고, "
                    "확인된 정보만으로 답합니다.\n</context>"
                ),
            }
            first_reason = getattr(llm_response, "finish_reason", "") or "unknown"
            for attempt in range(2):
                llm_response = self.llm.completion(messages=[*messages, nudge], tools=None)
                message = self._extract_text_tool_calls(llm_response.message)
                message.content = _strip_tool_markers(message.content or "")
                if (message.content or "").strip():
                    break
            # 빈 답이 몇 번 났는지 남긴다(service 가 실행 기록에 옮긴다)
            empties = list(conversation.state.get_agent_state("empty_final_reasons", []) or [])
            empties.append(first_reason if (message.content or "").strip() else f"{first_reason}+retries-empty")
            conversation.state.set_agent_state("empty_final_reasons", empties)

        if message.tool_calls:
            thought = message.content
            for tool_call in message.tool_calls:
                # Loop detection: block same tool+args after 3 repeats
                key = _tool_call_key(tool_call)
                self._tool_call_counts[key] = self._tool_call_counts.get(key, 0) + 1
                if self._tool_call_counts[key] > 3:
                    conversation.state.event_log.append(
                        AgentErrorEvent(
                            tool_name=tool_call.name,
                            tool_call_id=tool_call.id,
                            error=f"Blocked: repeated tool call ({self._tool_call_counts[key]}x). Move to a different action or provide a final answer.",
                        )
                    )
                    return

                tool = next((t for t in self.tools if t.name == tool_call.name), None)
                if tool is None:
                    conversation.state.event_log.append(
                        AgentErrorEvent(
                            tool_name=tool_call.name,
                            tool_call_id=tool_call.id,
                            error=f"Tool '{tool_call.name}' not found",
                        )
                    )
                    return

                try:
                    arguments = json.loads(tool_call.arguments) if tool_call.arguments else {}
                    action = tool.action_from_arguments(arguments)
                    action_event = ActionEvent(
                        tool_name=tool.name,
                        tool_call_id=tool_call.id,
                        thought=thought,
                        action=action,
                        llm_response_id=llm_response.id,
                    )
                    conversation.state.event_log.append(action_event)
                    observation = tool(action, conversation)
                    conversation.state.event_log.append(
                        ObservationEvent(
                            tool_name=tool.name,
                            tool_call_id=tool_call.id,
                            action_id=action_event.id,
                            observation=observation,
                        )
                    )
                    self._remember_observation(
                        conversation,
                        tool_name=tool.name,
                        action=action,
                        observation=observation,
                    )
                except Exception as exc:  # noqa: BLE001
                    conversation.state.event_log.append(
                        AgentErrorEvent(
                            tool_name=tool.name,
                            tool_call_id=tool_call.id,
                            error=str(exc),
                        )
                    )
                    self._remember_error(
                        conversation,
                        tool_name=tool.name,
                        error=str(exc),
                    )
                    return
            return

        conversation.state.event_log.append(
            MessageEvent(source="agent", role="assistant", content=message.content)
        )
        conversation.state.execution_status = ConversationExecutionStatus.FINISHED
