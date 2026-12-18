import json
import pytest
from unittest.mock import MagicMock, patch
import mysql.connector
from app.core.types.common import NodeInput
from app.nodes.built_in.databases.mysql.generic_mysql_node import GenericMySQLDBExecutor


@pytest.mark.asyncio
async def test_mysql_node_connection_positive():
    node = GenericMySQLDBExecutor()
    config = {
        "host": "test-host",
        "port": "3306",
        "user": "test-user",
        "password": "test-password",
        "database": "test-db",
    }

    with patch("mysql.connector.connect") as mock_connect:
        mock_conn = MagicMock()
        mock_connect.return_value = mock_conn

        conn = await node.get_connection(config)

        mock_connect.assert_called_once_with(
            host="test-host",
            user="test-user",
            passwd="test-password",
            database="test-db",
            port=3306,
        )
        assert conn == mock_conn


@pytest.mark.asyncio
async def test_mysql_node_connection_negative():
    node = GenericMySQLDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-conn-fail",
        data=json.dumps({
            "query_type": "select",
            "table_name": "users",
            "columns": ["id", "name"],
        }),
        config={
            "host": "localhost",
            "port": 3306,
            "user": "root",
            "password": "pwd",
            "database": "db",
        },
    )

    with patch("mysql.connector.connect", side_effect=mysql.connector.Error(msg="Connection refused")):
        result = await node.run(inp)
        assert result.status == "failure"
        assert "Connection refused" in result.error_message


@pytest.mark.asyncio
async def test_mysql_node_query_execution_error():
    node = GenericMySQLDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-exec-fail",
        data=json.dumps({
            "query_type": "select",
            "table_name": "users",
            "columns": ["id", "name"],
        }),
        config={
            "host": "localhost",
            "port": 3306,
            "user": "root",
            "password": "pwd",
            "database": "db",
        },
    )

    with patch.object(GenericMySQLDBExecutor, "get_connection") as mock_get_conn:
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = mysql.connector.Error(msg="Syntax error")
        mock_conn.cursor.return_value = mock_cursor
        mock_get_conn.return_value = mock_conn

        result = await node.run(inp)

        assert result.status == "failure"
        assert "Syntax error" in result.error_message


@pytest.mark.asyncio
async def test_mysql_node_execute_raw_query():
    node = GenericMySQLDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-raw",
        data=json.dumps({
            "query_type": "raw",
            "query": "SELECT id, name FROM users WHERE status = :status LIMIT 50",
            "params": {"status": "active"},
        }),
        config={
            "host": "localhost",
            "port": 3306,
            "user": "root",
            "password": "pwd",
            "database": "db",
        },
    )

    with patch.object(GenericMySQLDBExecutor, "get_connection") as mock_get_conn, \
         patch.object(GenericMySQLDBExecutor, "execute_query") as mock_exec_query:

        mock_conn = MagicMock()
        mock_get_conn.return_value = mock_conn
        mock_exec_query.return_value = [{"id": 1, "name": "Alice"}]

        result = await node.run(inp)

        assert result.status == "success"
        mock_exec_query.assert_called_once_with(
            mock_conn,
            "SELECT id, name FROM users WHERE status = %s LIMIT 50",
            "raw",
            ["active"],
        )
        assert json.loads(result.data) == {"rows": [{"id": 1, "name": "Alice"}], "rowcount": 1}


@pytest.mark.asyncio
async def test_mysql_node_select_explicit_columns_no_where():
    node = GenericMySQLDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-select-cols",
        data=json.dumps({
            "query_type": "select",
            "table_name": "users",
            "columns": ["id", "name"],
        }),
        config={
            "host": "localhost",
            "port": 3306,
            "user": "root",
            "password": "pwd",
            "database": "db",
        },
    )

    with patch.object(GenericMySQLDBExecutor, "get_connection") as mock_get_conn, \
         patch.object(GenericMySQLDBExecutor, "execute_query") as mock_exec_query:

        mock_conn = MagicMock()
        mock_get_conn.return_value = mock_conn
        mock_exec_query.return_value = [{"id": 1, "name": "Alice"}]

        result = await node.run(inp)

        assert result.status == "success"
        mock_exec_query.assert_called_once_with(
            mock_conn,
            "SELECT `id`, `name` FROM `users` LIMIT 100",
            "select",
            [],
        )


@pytest.mark.asyncio
async def test_mysql_node_select_with_named_where_and_limit():
    node = GenericMySQLDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-select-where",
        data=json.dumps({
            "query_type": "select",
            "table_name": "users",
            "columns": ["id", "name"],
            "condition": "age > :min_age AND status = :status",
            "params": {"min_age": 21, "status": "active"},
            "limit": 10,
        }),
        config={
            "host": "localhost",
            "port": 3306,
            "user": "root",
            "password": "pwd",
            "database": "db",
        },
    )

    with patch.object(GenericMySQLDBExecutor, "get_connection") as mock_get_conn, \
         patch.object(GenericMySQLDBExecutor, "execute_query") as mock_exec_query:

        mock_conn = MagicMock()
        mock_get_conn.return_value = mock_conn
        mock_exec_query.return_value = [{"id": 1, "name": "Alice"}]

        result = await node.run(inp)

        assert result.status == "success"
        mock_exec_query.assert_called_once_with(
            mock_conn,
            "SELECT `id`, `name` FROM `users` WHERE age > %s AND status = %s LIMIT 10",
            "select",
            [21, "active"],
        )


@pytest.mark.asyncio
async def test_mysql_node_execute_insert_query_positive():
    node = GenericMySQLDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-insert",
        data=json.dumps({
            "query_type": "insert",
            "table_name": "users",
            "values": {"name": "Bob", "email": "bob@example.com"},
        }),
        config={
            "host": "localhost",
            "port": 3306,
            "user": "root",
            "password": "pwd",
            "database": "db",
        },
    )

    with patch.object(GenericMySQLDBExecutor, "get_connection") as mock_get_conn, \
         patch.object(GenericMySQLDBExecutor, "execute_query") as mock_exec_query:

        mock_conn = MagicMock()
        mock_get_conn.return_value = mock_conn
        mock_exec_query.return_value = {"rowcount": 1, "lastrowid": 10}

        result = await node.run(inp)

        assert result.status == "success"
        mock_exec_query.assert_called_once_with(
            mock_conn,
            "INSERT INTO `users` (`name`, `email`) VALUES (%s, %s)",
            "insert",
            ["Bob", "bob@example.com"],
        )


@pytest.mark.asyncio
async def test_mysql_node_execute_update_query_positive():
    node = GenericMySQLDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-update",
        data=json.dumps({
            "query_type": "update",
            "table_name": "users",
            "values": {"status": "inactive"},
            "condition": "id = :id",
            "params": {"id": 5},
        }),
        config={
            "host": "localhost",
            "port": 3306,
            "user": "root",
            "password": "pwd",
            "database": "db",
        },
    )

    with patch.object(GenericMySQLDBExecutor, "get_connection") as mock_get_conn, \
         patch.object(GenericMySQLDBExecutor, "execute_query") as mock_exec_query:

        mock_conn = MagicMock()
        mock_get_conn.return_value = mock_conn
        mock_exec_query.return_value = {"rowcount": 1, "lastrowid": None}

        result = await node.run(inp)

        assert result.status == "success"
        mock_exec_query.assert_called_once_with(
            mock_conn,
            "UPDATE `users` SET `status` = %s WHERE id = %s",
            "update",
            ["inactive", 5],
        )


@pytest.mark.asyncio
async def test_mysql_node_update_query_negative_missing_condition():
    node = GenericMySQLDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-update-fail",
        data=json.dumps({
            "query_type": "update",
            "table_name": "users",
            "values": {"status": "inactive"},
        }),
        config={
            "host": "localhost",
            "port": 3306,
            "user": "root",
            "password": "pwd",
            "database": "db",
        },
    )

    result = await node.run(inp)
    assert result.status == "failure"
    assert "condition (WHERE clause) is required" in result.error_message


@pytest.mark.asyncio
async def test_mysql_node_execute_delete_query_positive():
    node = GenericMySQLDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-delete",
        data=json.dumps({
            "query_type": "delete",
            "table_name": "users",
            "condition": "id = :id",
            "params": {"id": 10},
        }),
        config={
            "host": "localhost",
            "port": 3306,
            "user": "root",
            "password": "pwd",
            "database": "db",
        },
    )

    with patch.object(GenericMySQLDBExecutor, "get_connection") as mock_get_conn, \
         patch.object(GenericMySQLDBExecutor, "execute_query") as mock_exec_query:

        mock_conn = MagicMock()
        mock_get_conn.return_value = mock_conn
        mock_exec_query.return_value = {"rowcount": 1, "lastrowid": None}

        result = await node.run(inp)

        assert result.status == "success"
        mock_exec_query.assert_called_once_with(
            mock_conn,
            "DELETE FROM `users` WHERE id = %s",
            "delete",
            [10],
        )


@pytest.mark.asyncio
async def test_mysql_node_delete_query_negative_missing_condition():
    node = GenericMySQLDBExecutor()
    inp = NodeInput(
        trace_id="test-trace-delete-fail",
        data=json.dumps({
            "query_type": "delete",
            "table_name": "users",
        }),
        config={
            "host": "localhost",
            "port": 3306,
            "user": "root",
            "password": "pwd",
            "database": "db",
        },
    )

    result = await node.run(inp)
    assert result.status == "failure"
    assert "condition (WHERE clause) is required" in result.error_message


@pytest.mark.asyncio
async def test_mysql_node_validation_failures():
    node = GenericMySQLDBExecutor()
    conn_cfg = {
        "host": "localhost",
        "port": 3306,
        "user": "root",
        "password": "pwd",
        "database": "db",
    }

    # Missing table_name for select
    inp = NodeInput(
        trace_id="test-trace-val-fail",
        data=json.dumps({"query_type": "select", "columns": ["id"]}),
        config=conn_cfg,
    )
    result = await node.run(inp)
    assert result.status == "failure"
    assert "table_name is required" in result.error_message

    # Wildcard '*' rejected for select
    inp_star = NodeInput(
        trace_id="test-trace-val-star",
        data=json.dumps({"query_type": "select", "table_name": "users", "columns": ["*"]}),
        config=conn_cfg,
    )
    res_star = await node.run(inp_star)
    assert res_star.status == "failure"
    assert "Wildcard '*' is not allowed" in res_star.error_message

    # Missing values for insert
    inp2 = NodeInput(
        trace_id="test-trace-val-fail-2",
        data=json.dumps({"query_type": "insert", "table_name": "users"}),
        config=conn_cfg,
    )
    result2 = await node.run(inp2)
    assert result2.status == "failure"
    assert "values must be a non-empty object" in result2.error_message


@pytest.mark.asyncio
async def test_mysql_node_registry_lookup():
    from app.nodes.registry import NodesRegistry

    node = GenericMySQLDBExecutor()
    await NodesRegistry.register(node)

    retrieved_node = NodesRegistry.get_node("generic_mysql_query_executor")
    assert retrieved_node is not None
    assert retrieved_node.name == "generic_mysql_query_executor"
    assert isinstance(retrieved_node, GenericMySQLDBExecutor)


@pytest.mark.asyncio
async def test_mysql_node_workflow_execution():
    from app.nodes.registry import NodesRegistry
    from app.workflows.executor import WorkflowExecutor

    node = GenericMySQLDBExecutor()
    await NodesRegistry.register(node)

    workflow_config = {
        "id": "test-mysql-workflow",
        "name": "MySQL Workflow",
        "nodes_structure": [
            {
                "id": "mysql-node-1",
                "type": "custom",
                "name": "generic_mysql_query_executor",
                "config": {
                    "connection": {
                        "host": "localhost",
                        "port": 3306,
                        "user": "root",
                        "password": "pwd",
                        "database": "db",
                    },
                    "query_type": "select",
                    "table_name": "users",
                    "columns": ["id", "name"],
                },
            }
        ],
        "edges": [],
    }

    executor = WorkflowExecutor(workflow_config)

    with patch.object(GenericMySQLDBExecutor, "get_connection") as mock_get_conn, \
         patch.object(GenericMySQLDBExecutor, "execute_query") as mock_exec_query:

        mock_conn = MagicMock()
        mock_get_conn.return_value = mock_conn
        mock_exec_query.return_value = [{"id": 1, "name": "Alice"}]

        result = await executor.execute_async(
            input_content="{}",
            trace_id="test-trace-workflow-mysql",
        )

        assert result.get("status") == "completed"

        node_history = {r["node_id"]: r for r in result.get("agents_executed", [])}
        assert "mysql-node-1" in node_history
        assert node_history["mysql-node-1"]["metadata"]["status"] == "success"

        mock_exec_query.assert_called_once()
        sql_arg = mock_exec_query.call_args[0][1]
        assert sql_arg == "SELECT `id`, `name` FROM `users` LIMIT 100"
