import json
import pytest
import sqlite3
from unittest.mock import MagicMock, patch
from app.core.types.common import NodeInput
from app.nodes.built_in.databases.sqlite.sqlite_node import SQLiteDBExecutor


@pytest.mark.asyncio
async def test_sqlite_connection_positive():
    node = SQLiteDBExecutor()
    config = {"path": "test-sqlite.db", "timeout": 10.0}

    with patch("sqlite3.connect") as mock_connect:
        mock_conn = MagicMock()
        mock_connect.return_value = mock_conn

        conn = await node.get_connection(config)

        mock_connect.assert_called_once_with("test-sqlite.db", timeout=10.0)
        assert conn == mock_conn


@pytest.mark.asyncio
async def test_sqlite_connection_negative():
    node = SQLiteDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-conn-fail",
        data=json.dumps({
            "query_type": "select",
            "table_name": "users",
            "columns": ["id", "name"],
        }),
        config={"path": "bad.db"},
    )

    with patch("sqlite3.connect", side_effect=sqlite3.Error("Connection error")):
        result = await node.run(inp)
        assert result.status == "failure"
        assert "Connection error" in result.error_message


@pytest.mark.asyncio
async def test_sqlite_query_execution_error():
    node = SQLiteDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-exec-fail",
        data=json.dumps({
            "query_type": "select",
            "table_name": "users",
            "columns": ["id", "name"],
        }),
        config={"path": "test.db"},
    )

    with patch.object(SQLiteDBExecutor, "get_connection") as mock_get_conn:
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = sqlite3.Error("Query execution syntax error")
        mock_conn.cursor.return_value = mock_cursor
        mock_get_conn.return_value = mock_conn

        result = await node.run(inp)

        assert result.status == "failure"
        assert "Query execution syntax error" in result.error_message


@pytest.mark.asyncio
async def test_sqlite_select_explicit_columns_default_limit():
    node = SQLiteDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-select-cols",
        data=json.dumps({
            "query_type": "select",
            "table_name": "users",
            "columns": ["id", "name"],
        }),
        config={"path": "test.db"},
    )

    with patch.object(SQLiteDBExecutor, "get_connection") as mock_get_conn, \
         patch.object(SQLiteDBExecutor, "execute_query") as mock_exec_query:

        mock_conn = MagicMock()
        mock_get_conn.return_value = mock_conn
        mock_exec_query.return_value = [{"id": 1, "name": "Alice"}]

        result = await node.run(inp)

        assert result.status == "success"
        mock_exec_query.assert_called_once_with(
            mock_conn,
            'SELECT "id", "name" FROM "users" LIMIT 100',
            "select",
            [],
        )
        assert json.loads(result.data) == {"rows": [{"id": 1, "name": "Alice"}], "rowcount": 1}


@pytest.mark.asyncio
async def test_sqlite_select_rejects_missing_or_wildcard_columns():
    node = SQLiteDBExecutor()

    inp_missing = NodeInput(
        trace_id="test-trace-select-no-cols",
        data=json.dumps({"query_type": "select", "table_name": "users"}),
        config={"path": "test.db"},
    )
    res_missing = await node.run(inp_missing)
    assert res_missing.status == "failure"
    assert "columns is required" in res_missing.error_message

    inp_star = NodeInput(
        trace_id="test-trace-select-star",
        data=json.dumps({"query_type": "select", "table_name": "users", "columns": ["*"]}),
        config={"path": "test.db"},
    )
    res_star = await node.run(inp_star)
    assert res_star.status == "failure"
    assert "Wildcard '*' is not allowed" in res_star.error_message


@pytest.mark.asyncio
async def test_sqlite_select_with_named_condition_where_prefix_and_limit():
    node = SQLiteDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-select-where",
        data=json.dumps({
            "query_type": "select",
            "table_name": "users",
            "columns": ["id", "name"],
            "condition": "WHERE age > :min_age AND status = :status",
            "params": {"min_age": 21, "status": "active"},
            "limit": 25,
        }),
        config={"path": "test.db"},
    )

    with patch.object(SQLiteDBExecutor, "get_connection") as mock_get_conn, \
         patch.object(SQLiteDBExecutor, "execute_query") as mock_exec_query:

        mock_conn = MagicMock()
        mock_get_conn.return_value = mock_conn
        mock_exec_query.return_value = [{"id": 1, "name": "Alice"}]

        result = await node.run(inp)

        assert result.status == "success"
        mock_exec_query.assert_called_once_with(
            mock_conn,
            'SELECT "id", "name" FROM "users" WHERE age > ? AND status = ? LIMIT 25',
            "select",
            [21, "active"],
        )


@pytest.mark.asyncio
async def test_sqlite_insert_query_positive():
    node = SQLiteDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-insert",
        data=json.dumps({
            "query_type": "insert",
            "table_name": "users",
            "values": {"name": "Bob", "age": 30},
        }),
        config={"path": "test.db"},
    )

    with patch.object(SQLiteDBExecutor, "get_connection") as mock_get_conn, \
         patch.object(SQLiteDBExecutor, "execute_query") as mock_exec_query:

        mock_conn = MagicMock()
        mock_get_conn.return_value = mock_conn
        mock_exec_query.return_value = {"rowcount": 1, "lastrowid": 10}

        result = await node.run(inp)

        assert result.status == "success"
        mock_exec_query.assert_called_once_with(
            mock_conn,
            'INSERT INTO "users" ("name", "age") VALUES (?, ?)',
            "insert",
            ["Bob", 30],
        )


@pytest.mark.asyncio
async def test_sqlite_update_query_positive():
    node = SQLiteDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-update",
        data=json.dumps({
            "query_type": "update",
            "table_name": "users",
            "values": {"age": 31},
            "condition": "name = :name",
            "params": {"name": "Alice"},
        }),
        config={"path": "test.db"},
    )

    with patch.object(SQLiteDBExecutor, "get_connection") as mock_get_conn, \
         patch.object(SQLiteDBExecutor, "execute_query") as mock_exec_query:

        mock_conn = MagicMock()
        mock_get_conn.return_value = mock_conn
        mock_exec_query.return_value = {"rowcount": 1, "lastrowid": None}

        result = await node.run(inp)

        assert result.status == "success"
        mock_exec_query.assert_called_once_with(
            mock_conn,
            'UPDATE "users" SET "age" = ? WHERE name = ?',
            "update",
            [31, "Alice"],
        )


@pytest.mark.asyncio
async def test_sqlite_update_query_negative_missing_condition():
    node = SQLiteDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-update-fail",
        data=json.dumps({
            "query_type": "update",
            "table_name": "users",
            "values": {"age": 31},
        }),
        config={"path": "test.db"},
    )

    result = await node.run(inp)
    assert result.status == "failure"
    assert "condition (WHERE clause) is required" in result.error_message


@pytest.mark.asyncio
async def test_sqlite_delete_query_positive():
    node = SQLiteDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-delete",
        data=json.dumps({
            "query_type": "delete",
            "table_name": "users",
            "condition": "id = :id",
            "params": {"id": 4},
        }),
        config={"path": "test.db"},
    )

    with patch.object(SQLiteDBExecutor, "get_connection") as mock_get_conn, \
         patch.object(SQLiteDBExecutor, "execute_query") as mock_exec_query:

        mock_conn = MagicMock()
        mock_get_conn.return_value = mock_conn
        mock_exec_query.return_value = {"rowcount": 1, "lastrowid": None}

        result = await node.run(inp)

        assert result.status == "success"
        mock_exec_query.assert_called_once_with(
            mock_conn,
            'DELETE FROM "users" WHERE id = ?',
            "delete",
            [4],
        )


@pytest.mark.asyncio
async def test_sqlite_delete_query_negative_missing_condition():
    node = SQLiteDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-delete-fail",
        data=json.dumps({
            "query_type": "delete",
            "table_name": "users",
        }),
        config={"path": "test.db"},
    )

    result = await node.run(inp)
    assert result.status == "failure"
    assert "condition (WHERE clause) is required" in result.error_message


@pytest.mark.asyncio
async def test_sqlite_missing_runtime_param_fails():
    node = SQLiteDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-missing-param",
        data=json.dumps({
            "query_type": "select",
            "table_name": "users",
            "columns": ["id"],
            "condition": "id = :id AND status = :status",
            "params": {"id": 1},
        }),
        config={"path": "test.db"},
    )

    result = await node.run(inp)
    assert result.status == "failure"
    assert "Missing runtime parameter ':status'" in result.error_message


@pytest.mark.asyncio
async def test_sqlite_input_contract_requires_only_query_type():
    from app.nodes.contracts import validate_contract

    node = SQLiteDBExecutor()
    rules = node.input_contract["rules"]
    required_fields = [r["field_name"] for r in rules if r.get("required") is True]
    assert required_fields == ["query_type"]

    inp_missing = NodeInput(
        trace_id="test-trace-missing-query-type",
        data=json.dumps({"table_name": "users"}),
        config={"path": "test.db"},
    )
    errors = validate_contract(node.input_contract, inp_missing, node_name=node.name)
    assert any("$.query_type is mandatory" in e for e in errors)

    inp_invalid = NodeInput(
        trace_id="test-trace-invalid-query-type",
        data=json.dumps({"query_type": "drop", "table_name": "users"}),
        config={"path": "test.db"},
    )
    result = await node.run(inp_invalid)
    assert result.status == "failure"
    assert "query_type" in result.error_message


@pytest.mark.asyncio
async def test_sqlite_input_contract_allows_extra_upstream_fields(tmp_path):
    """Action/tool nodes ignore extra unmapped upstream keys (additional_fields: true)."""
    db_file = tmp_path / "extra_fields.db"
    import sqlite3
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO users (id, name) VALUES (1, 'Alice')")
    conn.commit()
    conn.close()

    node = SQLiteDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-unknown-field",
        data=json.dumps({
            "query_type": "select",
            "table_name": "users",
            "columns": ["id"],
            "field_names": ["id"],
        }),
        config={"path": str(db_file)},
    )

    result = await node.run(inp)
    assert result.status == "success"


@pytest.mark.asyncio
async def test_sqlite_raw_query_named_params_and_no_wildcard():
    node = SQLiteDBExecutor()

    # Valid raw query with explicit columns and :named param + time literal containing colon
    inp = NodeInput(
        trace_id="test-trace-raw-sqlite",
        data=json.dumps({
            "query_type": "raw",
            "query": "SELECT id, name FROM users WHERE id = :id AND created_at > '2026-01-01 12:30:00'",
            "params": {"id": 1},
        }),
        config={"path": "test.db"},
    )

    with patch.object(SQLiteDBExecutor, "get_connection") as mock_get_conn, \
         patch.object(SQLiteDBExecutor, "execute_query") as mock_exec_query:

        mock_conn = MagicMock()
        mock_get_conn.return_value = mock_conn
        mock_exec_query.return_value = [{"id": 1, "name": "Alice"}]

        result = await node.run(inp)

        assert result.status == "success"
        mock_exec_query.assert_called_once_with(
            mock_conn,
            "SELECT id, name FROM users WHERE id = ? AND created_at > '2026-01-01 12:30:00'",
            "raw",
            [1],
        )
        assert json.loads(result.data) == {"rows": [{"id": 1, "name": "Alice"}], "rowcount": 1}

    # Wildcard SELECT * in raw query must be rejected
    inp_star = NodeInput(
        trace_id="test-trace-raw-star",
        data=json.dumps({
            "query_type": "raw",
            "query": "SELECT * FROM users WHERE id = :id",
            "params": {"id": 1},
        }),
        config={"path": "test.db"},
    )
    res_star = await node.run(inp_star)
    assert res_star.status == "failure"
    assert "SELECT *" in res_star.error_message
