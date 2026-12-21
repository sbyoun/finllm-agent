import pytest

from agent_runtime.tool.sql.run_sql import RunSQLAction, SQLErrorWithHint, make_run_sql_tool


def _tool(err):
    def runner(sql):
        raise err
    return make_run_sql_tool(runner)


def test_ora_00937_gets_hint():
    tool = _tool(RuntimeError("ORA-00937: not a single-group group function"))
    with pytest.raises(SQLErrorWithHint) as e:
        tool.executor(RunSQLAction(sql="select (select name from t) n, count(*) from x"))
    assert "ORA-00937" in str(e.value) and "MAX(name)" in str(e.value)


def test_other_error_unchanged():
    err = RuntimeError("ORA-00942: table or view does not exist")
    tool = _tool(err)
    with pytest.raises(RuntimeError) as e:
        tool.executor(RunSQLAction(sql="select 1 from nope"))
    assert e.value is err
