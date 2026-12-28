import abc
import json
import re
from typing import Any, Dict, List, Optional
import structlog

from ...base import BaseNode
from app.core.types.common import NodeInput, NodeOutput

logger = structlog.get_logger(__name__)

# Matches either a single-quoted SQL string literal (skipped) or a :named placeholder
# (excluding PostgreSQL ::type casts).
_NAMED_PARAM_TOKEN_RE = re.compile(
    r"('(?:''|[^'])*')|(?<!:):([A-Za-z_][A-Za-z0-9_]*)"
)

# Strips an optional leading WHERE keyword (case-insensitive) from condition strings.
_LEADING_WHERE_RE = re.compile(r"^\s*WHERE\s+", re.IGNORECASE)

# Detects forbidden SELECT * / SELECT DISTINCT * / SELECT alias.* in raw SQL (outside string literals).
_WILDCARD_SELECT_RE = re.compile(
    r"\bSELECT\s+(?:DISTINCT\s+)?(?:[A-Za-z_][A-Za-z0-9_]*\s*\.\s*)?\*(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


class DBExecutor(BaseNode, abc.ABC):
    """
    Abstract base for all SQL Database Executor nodes.

    Hoists unified SQL query generation, explicit-column enforcement (no ``SELECT *``),
    and ``:named`` runtime parameter compilation so every SQL dialect (MySQL, SQLite,
    PostgreSQL, etc.) shares one identical ``input_contract`` and execution flow.

    Plugin Author Guide
    -------------------
    To add a new SQL database node, subclass ``DBExecutor`` and define:
      1. ``db_type`` (e.g. ``"postgres"``, ``"mysql"``, ``"sqlite"``)
      2. ``placeholder_style``:
         - ``"qmark"``   -> ``?``       (SQLite)
         - ``"format"``  -> ``%s``      (MySQL / psycopg2)
         - ``"numeric"`` -> ``$1, $2``  (PostgreSQL / asyncpg)
      3. ``identifier_quote`` (``'"'`` for SQLite/Postgres, ``'`'`` for MySQL)
      4. ``get_connection(connection_config)``
      5. ``execute_query(connection, query, query_type, params=None)``

    Runtime Input Examples (``input_contract`` v2.0)
    ------------------------------------------------
    ``params`` always supplies runtime values bound to ``:named`` placeholders.

    1. SELECT (``columns`` required; ``*`` is forbidden; ``limit`` defaults to 100):
       ```json
       {
         "query_type": "select",
         "table_name": "users",
         "columns": ["id", "name", "email"],
         "condition": "status = :status AND age >= :min_age",
         "params": {"status": "active", "min_age": 21},
         "limit": 50
       }
       ```

    2. INSERT (``values`` key-value map required):
       ```json
       {
         "query_type": "insert",
         "table_name": "users",
         "values": {"name": "Alice", "email": "alice@example.com", "status": "active"}
       }
       ```

    3. UPDATE (``values`` and ``condition`` required):
       ```json
       {
         "query_type": "update",
         "table_name": "users",
         "values": {"status": "inactive"},
         "condition": "id = :id",
         "params": {"id": 42}
       }
       ```

    4. DELETE (``condition`` required):
       ```json
       {
         "query_type": "delete",
         "table_name": "users",
         "condition": "id = :id",
         "params": {"id": 42}
       }
       ```

    5. RAW SQL (``query`` with ``:named`` placeholders; ``SELECT *`` forbidden):
       ```json
       {
         "query_type": "raw",
         "query": "SELECT id, name FROM users WHERE status = :status LIMIT 25",
         "params": {"status": "active"}
       }
       ```
    """

    db_type: str = "generic_db"
    placeholder_style: str = "qmark"  # "qmark" (?), "format" (%s), or "numeric" ($1)
    identifier_quote: str = '"'
    default_select_limit: int = 100

    category: str = "database"
    node_type: str = "NODE"
    group: str = "Data"
    icon: str = "database"
    description: str = (
        "Abstract base for SQL database executor nodes. "
        "Provides unified parameterized SQL generation and :named runtime parameter binding."
    )
    version: str = "2.0"

    def __init__(self, **data):
        super().__init__(**data)
        self.logger = logger.bind(node_name=self.name, db_type=self.db_type)

    async def init(self) -> None:
        """Load from DB catalog + defaults (BaseNode standard)."""
        await super().init()

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        """Additional DB-specific validation beyond contract."""
        props = inp.config or self.properties

        has_connection = False
        if props.get("connection"):
            has_connection = True
        elif any(k in props for k in ["host", "database", "path", "user", "username"]):
            has_connection = True
        elif self.db_type == "sqlite":
            has_connection = True

        if not has_connection:
            error = {
                "error_code": "VALIDATION_ERROR",
                "error_message": "Missing mandatory DB fields: ['connection']",
                "status": "failure",
            }
            self.logger.warning("db_validation_failed", **error, trace_id=inp.trace_id)
            return NodeOutput(
                trace_id=inp.trace_id,
                data=json.dumps(error),
                status="failure",
                error_message=error["error_message"],
                error_code=400,
                metadata=error,
            )
        return None

    def _quote_identifier(self, identifier: str) -> str:
        """Quotes a table or column identifier to prevent SQL injection."""
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("Identifier must be a non-empty string.")
        cleaned = identifier.strip()
        if "*" in cleaned:
            raise ValueError("Wildcard '*' is not allowed; specify explicit column names.")
        q = self.identifier_quote
        return f"{q}{cleaned.replace(q, q + q)}{q}"

    def _placeholder_for(self, index: int) -> str:
        """Returns the driver-specific positional placeholder for 1-based index."""
        if self.placeholder_style == "qmark":
            return "?"
        if self.placeholder_style == "format":
            return "%s"
        if self.placeholder_style == "numeric":
            return f"${index}"
        raise ValueError(f"Unsupported placeholder_style: {self.placeholder_style}")

    def _compile_named_params(
        self,
        sql_fragment: str,
        params: Optional[Dict[str, Any]],
        start_index: int = 1,
    ) -> tuple[str, List[Any]]:
        """
        Rewrites ``:name`` placeholders into driver-specific positional placeholders
        and returns ``(compiled_sql, ordered_values)``.

        Single-quoted SQL string literals (e.g. ``'12:30:00'``) and PostgreSQL casts
        (e.g. ``::integer``) are preserved untouched.
        """
        param_map = params if isinstance(params, dict) else {}
        bound_values: List[Any] = []
        counter = start_index

        def _replace(match: re.Match) -> str:
            nonlocal counter
            literal = match.group(1)
            if literal is not None:
                return literal
            param_name = match.group(2)
            if param_name not in param_map:
                raise ValueError(f"Missing runtime parameter ':{param_name}' in params.")
            bound_values.append(param_map[param_name])
            token = self._placeholder_for(counter)
            counter += 1
            return token

        compiled = _NAMED_PARAM_TOKEN_RE.sub(_replace, sql_fragment)
        return compiled, bound_values

    def _strip_string_literals(self, sql: str) -> str:
        """Replaces single-quoted literals with empty quotes for safe structural checks."""
        return re.sub(r"'(?:''|[^'])*'", "''", sql)

    def _validate_no_wildcard_select(self, sql: str) -> None:
        """Rejects SELECT * queries to avoid latency and over-exposure security issues."""
        scrubbed = self._strip_string_literals(sql)
        if _WILDCARD_SELECT_RE.search(scrubbed):
            raise ValueError(
                "Wildcard 'SELECT *' is not allowed due to latency and security risks; "
                "specify explicit column names."
            )

    def _normalize_condition(self, condition: str) -> str:
        """Strips an optional leading WHERE keyword so both 'WHERE x = :x' and 'x = :x' work."""
        return _LEADING_WHERE_RE.sub("", condition.strip()).strip()

    async def _generate_sql_query(
        self,
        query_type: str,
        table_name: Optional[str] = None,
        columns: Optional[List[str]] = None,
        values: Optional[Dict[str, Any]] = None,
        condition: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = None,
        raw_query: Optional[str] = None,
    ) -> tuple[str, List[Any]]:
        """
        Unified SQL builder shared by all SQL database nodes.

        Generates a parameterized SQL statement and an ordered list of bind values
        using the subclass's ``placeholder_style`` and ``identifier_quote``.
        """
        if not query_type or not isinstance(query_type, str):
            raise ValueError("query_type is required.")

        q_type = query_type.strip().lower()

        if q_type == "raw":
            if not raw_query or not isinstance(raw_query, str) or not raw_query.strip():
                raise ValueError("query is required when query_type is 'raw'.")
            self._validate_no_wildcard_select(raw_query)
            return self._compile_named_params(raw_query.strip(), params)

        if q_type not in {"select", "insert", "update", "delete"}:
            raise ValueError(f"Unsupported query_type: {query_type}")

        if not table_name or not isinstance(table_name, str) or not table_name.strip():
            raise ValueError("table_name is required.")

        quoted_table = self._quote_identifier(table_name)

        if q_type == "select":
            if not columns or not isinstance(columns, list):
                raise ValueError(
                    "columns is required for SELECT; wildcard '*' is not allowed. "
                    "Provide explicit column names, e.g. [\"id\", \"name\"]."
                )
            quoted_cols = [self._quote_identifier(col) for col in columns]
            sql = f"SELECT {', '.join(quoted_cols)} FROM {quoted_table}"
            sql_params: List[Any] = []

            if condition and str(condition).strip():
                norm_cond = self._normalize_condition(str(condition))
                compiled_cond, cond_params = self._compile_named_params(norm_cond, params)
                sql += f" WHERE {compiled_cond}"
                sql_params.extend(cond_params)

            # Enforce a positive integer LIMIT on SELECT (default 100) to prevent unbounded scans.
            effective_limit = self.default_select_limit if limit is None else limit
            if isinstance(effective_limit, bool) or not isinstance(effective_limit, int) or effective_limit <= 0:
                raise ValueError("limit must be a positive integer.")
            sql += f" LIMIT {effective_limit}"
            return sql, sql_params

        if q_type == "insert":
            if not values or not isinstance(values, dict):
                raise ValueError(
                    "values must be a non-empty object mapping column names to values for INSERT."
                )
            col_names = list(values.keys())
            col_vals = list(values.values())
            quoted_cols = [self._quote_identifier(c) for c in col_names]
            placeholders = [self._placeholder_for(i) for i in range(1, len(col_vals) + 1)]
            sql = (
                f"INSERT INTO {quoted_table} ({', '.join(quoted_cols)}) "
                f"VALUES ({', '.join(placeholders)})"
            )
            return sql, col_vals

        if q_type == "update":
            if not values or not isinstance(values, dict):
                raise ValueError(
                    "values must be a non-empty object mapping column names to values for UPDATE."
                )
            if not condition or not str(condition).strip():
                raise ValueError("condition (WHERE clause) is required for UPDATE.")

            col_names = list(values.keys())
            col_vals = list(values.values())
            set_clauses = [
                f"{self._quote_identifier(c)} = {self._placeholder_for(i)}"
                for i, c in enumerate(col_names, start=1)
            ]
            norm_cond = self._normalize_condition(str(condition))
            compiled_cond, cond_params = self._compile_named_params(
                norm_cond, params, start_index=len(col_vals) + 1
            )
            sql = f"UPDATE {quoted_table} SET {', '.join(set_clauses)} WHERE {compiled_cond}"
            return sql, col_vals + cond_params

        # q_type == "delete"
        if not condition or not str(condition).strip():
            raise ValueError("condition (WHERE clause) is required for DELETE.")
        norm_cond = self._normalize_condition(str(condition))
        compiled_cond, cond_params = self._compile_named_params(norm_cond, params)
        sql = f"DELETE FROM {quoted_table} WHERE {compiled_cond}"
        return sql, cond_params

    @abc.abstractmethod
    async def get_connection(self, connection_config: Dict[str, Any]):
        """Return a DB connection / engine using node connection properties."""
        pass

    @abc.abstractmethod
    async def execute_query(
        self,
        connection,
        query: str,
        query_type: str,
        params: Optional[Any] = None,
    ) -> Any:
        """DB-specific execution with positional parameterization (prevents SQL injection)."""
        pass

    async def execute(self, inp: NodeInput) -> NodeOutput:
        """
        Unified execution flow for all SQL database executor nodes.
        Resolves config/runtime inputs, compiles parameterized SQL, executes, and closes connection.
        """
        trace_id = inp.trace_id
        self.logger.info("db_node_execution_started", trace_id=trace_id, node_name=self.name, db_type=self.db_type)

        try:
            data = json.loads(inp.data) if inp.data else {}
        except (json.JSONDecodeError, TypeError):
            data = {}

        config = inp.config or {}
        connection_config = config.get("connection") or config

        def get_field(key: str):
            if config.get(key) is not None and config.get(key) != "":
                return config.get(key)
            if isinstance(data, dict) and data.get(key) is not None:
                return data.get(key)
            return config.get(key)

        query_type = get_field("query_type")
        table_name = get_field("table_name")
        columns = get_field("columns")
        values = get_field("values")
        condition = get_field("condition")
        limit = get_field("limit")
        raw_query = get_field("query")
        # Bind :named params from config defaults, flat runtime fields (v2 tool mapping),
        # and explicit nested data["params"] (highest precedence).
        _reserved_sql_keys = {"query_type", "table_name", "columns", "values", "condition", "limit", "query", "params"}
        cfg_params = config.get("params") if isinstance(config.get("params"), dict) else {}
        flat_rt = (
            {k: v for k, v in data.items() if k not in _reserved_sql_keys}
            if isinstance(data, dict)
            else {}
        )
        rt_params = data.get("params") if isinstance(data, dict) and isinstance(data.get("params"), dict) else {}
        merged_params = {**cfg_params, **flat_rt, **rt_params}
        params = merged_params if merged_params else None

        conn = None
        try:
            query, bound_params = await self._generate_sql_query(
                query_type=query_type,
                table_name=table_name,
                columns=columns,
                values=values,
                condition=condition,
                params=params,
                limit=limit,
                raw_query=raw_query,
            )
            conn = await self.get_connection(connection_config)
            self.logger.info("db_query_executing", trace_id=trace_id, query_type=query_type)
            result = await self.execute_query(conn, query, query_type, bound_params)
            self.logger.info("db_query_executed_successfully", trace_id=trace_id, query_type=query_type)

            output_payload = (
                {"rows": result, "rowcount": len(result)}
                if isinstance(result, list) and self.output_contract
                else result
            )
            return NodeOutput(
                trace_id=trace_id,
                data=self.set_output_data(inp, output_payload),
                status="success",
                metadata={
                    "query_type": query_type,
                    "db_type": self.db_type,
                    "row_count": (
                        len(result)
                        if isinstance(result, list)
                        else (result.get("rowcount", 0) if isinstance(result, dict) else 0)
                    ),
                },
            )

        except Exception as e:
            self.logger.error("db_node_execution_failed", trace_id=trace_id, error=str(e), exc_info=True)
            return NodeOutput(
                trace_id=trace_id,
                data=json.dumps({"error": str(e)}),
                status="failure",
                error_message=f"{self.db_type.upper()} execution failed: {e}",
                error_code=500,
            )
        finally:
            if conn:
                try:
                    conn.close()
                    self.logger.info("db_connection_closed", trace_id=trace_id)
                except Exception as ex:
                    self.logger.warning("db_connection_close_failed", trace_id=trace_id, error=str(ex))
