import json
from typing import Any, Dict, Optional
import mysql.connector
from ..base import DBExecutor


class GenericMySQLDBExecutor(DBExecutor):
    """
    Concrete MySQL Database Executor Node.
    Inherits unified SQL generation and :named parameter compilation from DBExecutor.
    """

    db_type: str = "mysql"
    placeholder_style: str = "format"  # Uses %s positional placeholders
    identifier_quote: str = "`"

    async def get_connection(self, connection_config: Dict[str, Any]):
        """Get MySQL connection using configuration properties."""
        self.logger.info(
            "acquiring_mysql_connection",
            database=connection_config.get("database"),
            host=connection_config.get("host"),
        )

        try:
            port_val = connection_config.get("port", 3306)
            port = int(port_val) if port_val is not None else 3306
        except (ValueError, TypeError):
            port = 3306

        username = connection_config.get("username") or connection_config.get("user") or "root"

        try:
            conn = mysql.connector.connect(
                host=connection_config.get("host", "127.0.0.1"),
                user=username,
                passwd=connection_config.get("password", "password"),
                database=connection_config.get("database", "enterprise_gateway"),
                port=port,
            )
            self.logger.info("mysql_connection_acquired", database=connection_config.get("database"))
            return conn
        except Exception as e:
            self.logger.error(
                "mysql_connection_failed",
                database=connection_config.get("database"),
                username=username,
                error=str(e),
            )
            err_msg = getattr(e, "msg", None) or str(e)
            raise RuntimeError(f"MySQL connection failed: {err_msg}") from e

    async def execute_query(
        self,
        connection,
        query: str,
        query_type: str,
        params: Optional[Any] = None,
    ) -> Any:
        """
        Execute parameterized SQL on MySQL.
        Returns list of dicts for SELECT queries, or rowcount/lastrowid for write queries.
        """
        self.logger.debug("mysql_query_executing", query_type=query_type, query=query)
        q_type_str = (query_type or "").strip().lower()

        try:
            cursor = connection.cursor(dictionary=True)
            if params is not None and len(params) > 0:
                safe_params = [
                    json.dumps(p) if isinstance(p, (dict, list)) else p
                    for p in params
                ]
                cursor.execute(query, safe_params)
            else:
                cursor.execute(query)

            is_select = q_type_str == "select" or (
                q_type_str == "raw" and query.strip().upper().startswith("SELECT")
            )

            if is_select:
                result = cursor.fetchall()
                self.logger.info("mysql_query_executed", query_type=query_type, row_count=len(result))
            else:
                connection.commit()
                result = {"rowcount": cursor.rowcount, "lastrowid": cursor.lastrowid}
                self.logger.info(
                    "mysql_query_executed",
                    query_type=query_type,
                    rowcount=cursor.rowcount,
                    lastrowid=cursor.lastrowid,
                )

            cursor.close()
            return result

        except mysql.connector.Error as e:
            self.logger.error("mysql_query_execution_failed", query_type=query_type, error=str(e))
            raise RuntimeError(f"MySQL execution error: {e}") from e
