import sqlite3
from typing import Any, Dict, Optional
from ..base import DBExecutor


class SQLiteDBExecutor(DBExecutor):
    """
    Concrete SQLite Database Executor Node.
    Uses Python's built-in sqlite3 driver and inherits unified SQL generation
    and :named parameter compilation from DBExecutor.
    """

    db_type: str = "sqlite"
    placeholder_style: str = "qmark"  # Uses ? positional placeholders
    identifier_quote: str = '"'

    async def get_connection(self, connection_config: Dict[str, Any]):
        """Get SQLite connection from node properties."""
        self.logger.info(
            "getting_sqlite_connection",
            connection_config=connection_config,
            node_name=self.name,
            db_type=self.db_type,
        )
        database_path = connection_config.get("path") or connection_config.get("database") or "./database.db"
        timeout = connection_config.get("timeout", 5.0)  # Default timeout of 5 seconds
        conn = sqlite3.connect(database_path, timeout=float(timeout))
        conn.row_factory = sqlite3.Row

        self.logger.info("acquired_sqlite_connection", database=database_path)
        return conn

    async def execute_query(
        self,
        connection,
        query: str,
        query_type: str,
        params: Optional[Any] = None,
    ) -> Any:
        """
        Execute parameterized SQL on SQLite.
        Returns list of dicts for SELECT queries, or rowcount/lastrowid for write queries.
        """
        self.logger.info("sqlite_query_executing", query_type=query_type, query=query)
        q_type_str = (query_type or "").strip().lower()

        try:
            cursor = connection.cursor()
            if params is not None and len(params) > 0:
                cursor.execute(query, params)
            else:
                cursor.execute(query)

            is_select = q_type_str == "select" or (
                q_type_str == "raw" and query.strip().upper().startswith("SELECT")
            )

            if is_select:
                rows = cursor.fetchall()
                result = [dict(row) for row in rows]
                self.logger.info("sqlite_query_executed", query_type=query_type, row_count=len(result))
            else:
                connection.commit()
                result = {"rowcount": cursor.rowcount, "lastrowid": cursor.lastrowid}
                self.logger.info(
                    "sqlite_query_executed",
                    query_type=query_type,
                    rowcount=cursor.rowcount,
                    lastrowid=cursor.lastrowid,
                )

            cursor.close()
            return result

        except sqlite3.Error as e:
            self.logger.error("sqlite_query_execution_failed", query_type=query_type, error=str(e))
            raise RuntimeError(f"SQLite execution error: {e}") from e
