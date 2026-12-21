from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

import os

import oracledb

from agent_runtime.env import require_env


def _json_safe(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


# DB 호출 한 번의 최대 시간(ms). 없으면 DB 쪽이 끊겼을 때 호출이 영영 돌아오지 않아 답이 멈춘다
# (2026-12-21 10:21 DB 끊김 때 스테이징 시나리오가 300초씩 멈춤). 에이전트 SQL 은 무거울 수 있어 넉넉히 둔다.
CALL_TIMEOUT_MS = int(os.environ.get("RUNTIME_DB_CALL_TIMEOUT_MS", "120000"))


class OracleSQLRunner:
    def __init__(self) -> None:
        self._conn: oracledb.Connection | None = None

    def _connect(self) -> oracledb.Connection:
        if self._conn is not None:
            return self._conn

        self._conn = oracledb.connect(
            user=require_env("DB_USERNAME"),
            password=require_env("DB_PASSWORD"),
            dsn=require_env("TNS_ALIAS"),
            config_dir=require_env("WALLET_PATH"),
            wallet_location=require_env("WALLET_PATH"),
            wallet_password=require_env("WALLET_PASSWORD"),
            tcp_connect_timeout=20,
        )
        if CALL_TIMEOUT_MS > 0:
            self._conn.call_timeout = CALL_TIMEOUT_MS
        return self._conn

    def _drop(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def __call__(self, sql: str) -> tuple[list[str], list[dict]]:
        conn = self._connect()
        try:
            return self._run(conn, sql)
        except oracledb.Error as exc:
            # 시간 초과·연결 끊김 뒤의 연결은 다시 쓰지 않는다(다음 호출이 새로 연결)
            msg = str(exc)
            if any(code in msg for code in ("DPY-4024", "DPI-1067", "DPY-4011", "DPY-1001", "ORA-03113", "ORA-03135")):
                self._drop()
            raise

    @staticmethod
    def _run(conn: oracledb.Connection, sql: str) -> tuple[list[str], list[dict]]:
        with conn.cursor() as cursor:
            cursor.execute(sql)
            description = cursor.description or []
            columns = [item[0].lower() for item in description]
            rows = [
                {
                    columns[idx]: _json_safe(value)
                    for idx, value in enumerate(row)
                }
                for row in cursor.fetchall()
            ]
        return columns, rows
