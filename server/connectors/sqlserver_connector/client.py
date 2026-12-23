"""Talks to SQL Server through Microsoft's ODBC driver.

Every query goes through ``sp_executesql`` with its parameters declared, so a
parameter value is data and never SQL. The timeout is set on the connection and
the row limit on the fetch, so neither depends on the query text. A run is
rolled back when it ends, so it keeps no change it made.

pyodbc is imported when a connection is opened: it needs the ODBC driver
manager, which the server image installs and a test runner may not have.
"""

from __future__ import annotations

import datetime
import decimal
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import requests

from utils.web.outbound import allowed_private_host, checked_addresses

logger = logging.getLogger(__name__)

DRIVER = "ODBC Driver 18 for SQL Server"
LOGIN_TIMEOUT_SECONDS = 10
# A compile check never runs the query, so it needs far less than a run.
COMPILE_TIMEOUT_SECONDS = 10
MAX_CELL_CHARS = 2_000
MAX_PARAM_CHARS = 4_000
# Azure SQL Database, Managed Instance, Synapse and Fabric, in each Azure cloud.
_ROUTED_BY_NAME = (
    ".database.windows.net", ".database.usgovcloudapi.net", ".database.chinacloudapi.cn",
    ".sql.azuresynapse.net", ".datawarehouse.fabric.microsoft.com", ".database.fabric.microsoft.com",
)
# TEXTSIZE counts bytes. A character takes up to four in UTF-8 and UTF-16, and one
# more character than a cell keeps lets the cut show.
_TEXTSIZE = (MAX_CELL_CHARS + 1) * 4

PARAM_NAME = re.compile(r"^[A-Za-z_]\w{0,63}$", re.ASCII)
_HOST = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]{0,251}[A-Za-z0-9])?$")

# SQL Server's own error numbers, read from the end of the driver message.
_LOGIN_FAILED = {18456, 18452, 18486, 18487, 18488}
_CANNOT_OPEN_DATABASE = {4060}
_SERVER_MARKER = "[SQL Server]"


class SQLServerError(Exception):
    """A failure with a message that is safe to show: it never holds the password."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


@dataclass(frozen=True)
class Target:
    host: str
    port: int
    database: str
    username: str
    password: str
    trust_server_certificate: bool = False

    @classmethod
    def from_record(cls, record: Dict[str, Any]) -> "Target":
        return cls(
            host=record["host"],
            port=int(record["port"]),
            database=record["database"],
            username=record["username"],
            password=record["password"],
            trust_server_certificate=bool(record.get("trust_server_certificate")),
        )


def valid_host(host: str) -> bool:
    return bool(_HOST.match(host or ""))


def _braced(value: str) -> str:
    # ODBC reads {...} literally, with } doubled. Without this a ; in a password
    # would start a new keyword.
    return "{" + value.replace("}", "}}") + "}"


def connection_string(target: Target, address: Optional[str] = None) -> str:
    """address is where to connect, when the host was resolved already. The
    certificate is still checked against the host's name."""
    if not valid_host(target.host):
        raise SQLServerError("config", "The host is not a valid host name or address")
    parts = [
        f"DRIVER={_braced(DRIVER)}",
        f"SERVER={_braced(f'tcp:{address or target.host},{int(target.port)}')}",
        f"DATABASE={_braced(target.database)}",
        f"UID={_braced(target.username)}",
        f"PWD={_braced(target.password)}",
        "Encrypt=yes",
        f"TrustServerCertificate={'yes' if target.trust_server_certificate else 'no'}",
        "APP=Aurora",
    ]
    if address and address != target.host:
        parts.append(f"HostNameInCertificate={_braced(target.host)}")
    return ";".join(parts) + ";"


def _server_detail(exc: Exception) -> tuple:
    """(SQL Server's own message, its error number) from a driver error."""
    text = str(exc.args[1]) if len(exc.args) > 1 else str(exc)
    start = text.find(_SERVER_MARKER)
    if start < 0:
        return "", None
    # "[SQL Server]Invalid column name 'x'. (207) (SQLExecDirectW)"
    message, last = _last_bracket(text[start + len(_SERVER_MARKER):])
    if last is None or not last.startswith("SQL"):
        message = text[start + len(_SERVER_MARKER):].strip()
    without_number, number = _last_bracket(message)
    if number is not None and number.isdigit():
        return without_number, int(number)
    return message, None


def _last_bracket(text: str) -> tuple:
    """(text before a trailing "(...)", what the brackets hold), or (text, None) without one."""
    text = text.strip()
    opening = text.rfind("(")
    if not text.endswith(")") or opening < 0:
        return text, None
    return text[:opening].rstrip(), text[opening + 1:-1]


def _sqlstate(exc: Exception) -> str:
    return str(exc.args[0]) if exc.args else ""


def _connect_error(exc: Exception, target: Target) -> SQLServerError:
    message, number = _server_detail(exc)
    text = str(exc).lower()
    if number in _LOGIN_FAILED or _sqlstate(exc) == "28000":
        return SQLServerError("auth", "SQL Server rejected the login or password")
    if number in _CANNOT_OPEN_DATABASE:
        return SQLServerError(
            "database",
            f"This login cannot open database {target.database}. Check the name, and that the login has a user in it.",
        )
    if "certificate" in text or "ssl" in text or "tls" in text:
        return SQLServerError(
            "tls",
            "The server's TLS certificate is not trusted. Amazon RDS and SQL Server on a VM often use a "
            "certificate Aurora cannot verify: turn on Trust the server certificate to connect anyway.",
        )
    if message:
        return SQLServerError("sql", message)
    return SQLServerError(
        "network",
        f"Could not reach {target.host}:{target.port}. Check the host and port, and that a firewall or "
        "security group lets Aurora connect.",
    )


def connect(target: Target, query_timeout: int):
    try:
        import pyodbc
    except ImportError as exc:
        raise SQLServerError("driver", "The SQL Server driver is not installed on this Aurora server") from exc
    conn = _open(pyodbc, target)
    # Applies to every statement on this connection. The driver cancels at the deadline.
    conn.timeout = int(query_timeout)
    return conn


def _open(pyodbc, target: Target):
    """Connect to the first address that answers. An availability group listener
    across subnets has an address in each, and only one of them answers. Anything
    but an unreachable address is reported at once."""
    addresses: List[Optional[str]] = list(_addresses(target))
    if target.host.lower().rstrip(".").endswith(_ROUTED_BY_NAME):
        # Azure SQL's gateway finds the server by the name the login carries, and
        # refuses an address. Microsoft runs these zones, so nobody else can point
        # the name somewhere else once it has been checked.
        addresses = [None]
    for address in addresses:
        try:
            return pyodbc.connect(connection_string(target, address), autocommit=True, timeout=LOGIN_TIMEOUT_SECONDS)
        except pyodbc.Error as exc:
            error = _connect_error(exc, target)
            if error.kind != "network" or address == addresses[-1]:
                raise error from None
    raise SQLServerError("network", f"{target.host} has no address")


def _addresses(target: Target) -> List[str]:
    """Resolve the host once, under the policy every connector's outbound connection
    follows: never loopback or link-local, private only where the operator allows it."""
    if not valid_host(target.host):
        raise SQLServerError("config", "The host is not a valid host name or address")
    try:
        return checked_addresses(target.host, int(target.port), any_address=allowed_private_host(target.host))
    except requests.exceptions.InvalidURL:
        raise SQLServerError(
            "network",
            f"Aurora cannot connect to {target.host}: it does not resolve, or it resolves to a loopback, "
            "link-local or reserved address, or to a private one this Aurora server is not allowed to reach.",
        ) from None


def _query_error(exc: Exception) -> SQLServerError:
    if _sqlstate(exc) == "HYT00":
        return SQLServerError("timeout", "The query was stopped at the timeout")
    message, _number = _server_detail(exc)
    return SQLServerError("sql", message or "SQL Server returned an error")


def _cell(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, decimal.Decimal):
        # A float would change the digits a DBA reads.
        return str(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        text = "0x" + raw[: MAX_CELL_CHARS // 2].hex().upper()
        return text + ("…" if len(raw) > MAX_CELL_CHARS // 2 else "")
    text = str(value)
    if len(text) > MAX_CELL_CHARS:
        return text[:MAX_CELL_CHARS] + "…"
    return text


def _statement(sql: str, params: Dict[str, str]) -> tuple:
    """sp_executesql with every parameter declared. The SQL travels as a parameter too."""
    names = list(params)
    for name in names:
        if not PARAM_NAME.match(name):
            raise SQLServerError("params", f"'{name}' is not a valid parameter name")
    declared = ", ".join(f"@{name} nvarchar({MAX_PARAM_CHARS})" for name in names)
    assigned = "".join(f", @{name} = ?" for name in names)
    text = f"EXEC sp_executesql ?, ?{assigned}"
    return text, [sql, declared, *[params[name] for name in names]]


def _wide_text(raw: Optional[bytes]) -> Optional[str]:
    return None if raw is None else raw.decode("utf-16-le", "replace")


def run(conn, sql: str, params: Dict[str, str], row_limit: int) -> Dict[str, Any]:
    """The first result set that has columns, cut at row_limit rows.

    Statements after it still run, and an error in one fails the run. A cut result
    cancels the rest of the batch instead, so a later error is not seen there.

    Every run is rolled back, so no change a query makes is kept, in chat or in an
    investigation. An approved query cannot COMMIT (queries.clean refuses it).
    """
    import pyodbc

    statement, values = _statement(sql, params)
    # The TEXTSIZE cut can split a character in two. Show that as U+FFFD instead
    # of failing the run.
    for sql_type in (pyodbc.SQL_WCHAR, pyodbc.SQL_WVARCHAR, pyodbc.SQL_WLONGVARCHAR):
        conn.add_output_converter(sql_type, _wide_text)
    # The driver then opens a transaction with the first statement; rollback() ends it.
    conn.autocommit = False
    cursor = conn.cursor()
    try:
        try:
            # ODBC pools connections, and a compile check leaves NOEXEC on its session.
            # Under NOEXEC the query would compile, return nothing, and look like no rows.
            cursor.execute("SET NOEXEC OFF")
            # Every statement opens a transaction, so one after a ROLLBACK in the
            # query is not committed on its own either.
            cursor.execute("SET IMPLICIT_TRANSACTIONS ON")
            # SQL Server cuts large values before sending them, so a wide cell
            # never reaches Aurora whole.
            cursor.execute(f"SET TEXTSIZE {_TEXTSIZE}")
            cursor.execute(statement, values)
            # Statements before the SELECT (a SET, an insert into a temp table) give no columns.
            while cursor.description is None:
                if not cursor.nextset():
                    return {"columns": [], "rows": [], "row_count": 0, "truncated": False}
            columns = [col[0] for col in cursor.description]
            fetched = cursor.fetchmany(row_limit + 1)
            truncated = len(fetched) > row_limit
            if not truncated:
                # A later statement's error only arrives when its result is reached:
                # without this, "SELECT 1; THROW ..." would be reported as a success.
                more = cursor.nextset()
                while more:
                    more = cursor.nextset()
        except pyodbc.Error as exc:
            raise _query_error(exc) from None
        if truncated:
            fetched = fetched[:row_limit]
            # Stop the server producing rows nobody reads.
            try:
                cursor.cancel()
            except pyodbc.Error:
                pass  # The rows are already read; a failed cancel only costs the server some work.
        rows = [[_cell(v) for v in row] for row in fetched]
        return {"columns": columns, "rows": rows, "row_count": len(rows), "truncated": truncated}
    finally:
        try:
            cursor.close()
        except Exception:
            pass  # The result, or the error being raised, matters more than a failed close.
        _roll_back(conn)


def _roll_back(conn) -> None:
    """Undo whatever the run changed. If that fails, the connection is closed by the caller
    without a commit, and SQL Server rolls the open transaction back."""
    try:
        conn.rollback()
    except Exception:
        logger.warning("[SQLServer] Rollback after a run failed; the connection is closed without a commit")


def compile_error(target: Target, sql: str, param_names: List[str]) -> Optional[str]:
    """SQL Server's message when this query does not compile, or None.

    NOEXEC compiles without running. ODBC pools connections, so the session goes
    back to the pool when this closes: NOEXEC is turned off again first, and run()
    turns it off too in case that failed.
    """
    error = None
    for name in param_names:
        if not PARAM_NAME.match(name):
            return f"'{name}' is not a valid parameter name"
    conn = connect(target, COMPILE_TIMEOUT_SECONDS)
    try:
        import pyodbc

        cursor = conn.cursor()
        try:
            cursor.execute("SET NOEXEC ON")
            declared = "".join(f"DECLARE @{name} nvarchar({MAX_PARAM_CHARS});\n" for name in param_names)
            cursor.execute(declared + sql)
        except pyodbc.Error as exc:
            error = _query_error(exc).message
        finally:
            try:
                cursor.execute("SET NOEXEC OFF")
            except pyodbc.Error:
                pass  # Safe to ignore: every run turns NOEXEC off before it starts.
            cursor.close()
        if error is None:
            error = _missing_object(conn, sql, param_names)
    finally:
        conn.close()
    return error


_INVALID_OBJECT = 208


def _missing_object(conn, sql: str, param_names: List[str]) -> Optional[str]:
    """SQL Server's message when a table or view the query reads does not exist.

    NOEXEC does not catch one: SQL Server looks up names when a statement runs.
    sp_describe_first_result_set looks them up without running anything, up to the
    statement that returns rows. Anything else it reports (a temp table, say) is not
    a reason to refuse the query."""
    import pyodbc

    declared = ", ".join(f"@{name} nvarchar({MAX_PARAM_CHARS})" for name in param_names) or None
    cursor = conn.cursor()
    try:
        cursor.execute("EXEC sp_describe_first_result_set @tsql = ?, @params = ?", [sql, declared])
    except pyodbc.Error as exc:
        message, number = _server_detail(exc)
        if number == _INVALID_OBJECT:
            return message
    finally:
        cursor.close()
    return None


# The first right this login has that a read does not need, or NULL. Aurora connects
# only with a login that has none: a rollback cannot undo a procedure that commits,
# or a change made outside the database. It covers the rights SQL Server reports for
# the server and the database, every grant to the login, its roles and public, and
# every object the login owns. EXECUTE on a function is allowed, since a function
# cannot change data.
_READ_RIGHTS = "('CONNECT', 'CONNECT SQL', 'CONNECT ANY DATABASE', 'SELECT', 'SELECT ALL USER SECURABLES', 'SHOWPLAN', 'REFERENCES')"
_FUNCTIONS = "('FN', 'FS', 'IF', 'TF', 'FT', 'AF')"
_WRITE_RIGHT = f"""
SET NOCOUNT ON;
DECLARE @right nvarchar(400);
-- Only these editions give a login rights on the server; Azure SQL Database does not.
IF CAST(SERVERPROPERTY('EngineEdition') AS int) IN (1, 2, 3, 4, 8)
    SELECT TOP (1) @right = permission_name + ' on the server' FROM sys.fn_my_permissions(NULL, 'SERVER')
    WHERE permission_name NOT IN {_READ_RIGHTS} AND permission_name NOT LIKE 'VIEW %';
IF @right IS NULL
    SELECT TOP (1) @right = permission_name + ' on the database' FROM sys.fn_my_permissions(NULL, 'DATABASE')
    WHERE permission_name NOT IN {_READ_RIGHTS} AND permission_name NOT LIKE 'VIEW %';
IF @right IS NULL
    WITH mine AS (
        SELECT DATABASE_PRINCIPAL_ID() AS id
        UNION SELECT principal_id FROM sys.database_principals WHERE type = 'R' AND IS_ROLEMEMBER(name) = 1
    )
    SELECT TOP (1) @right = p.permission_name + ' on ' + CASE p.class
        WHEN 1 THEN QUOTENAME(OBJECT_SCHEMA_NAME(p.major_id)) + '.' + QUOTENAME(OBJECT_NAME(p.major_id))
        WHEN 3 THEN 'schema ' + QUOTENAME(SCHEMA_NAME(p.major_id))
        ELSE LOWER(p.class_desc) END
    FROM sys.database_permissions p
    LEFT JOIN sys.all_objects o ON p.class = 1 AND o.object_id = p.major_id
    WHERE p.state IN ('G', 'W') AND p.grantee_principal_id IN (SELECT id FROM mine)
      AND p.permission_name NOT IN {_READ_RIGHTS} AND p.permission_name NOT LIKE 'VIEW %'
      AND COALESCE(o.is_ms_shipped, 0) = 0
      AND NOT (p.permission_name = 'EXECUTE' AND o.type IN {_FUNCTIONS});
IF @right IS NULL
    WITH mine AS (
        SELECT DATABASE_PRINCIPAL_ID() AS id
        UNION SELECT principal_id FROM sys.database_principals WHERE type = 'R' AND IS_ROLEMEMBER(name) = 1
    )
    SELECT TOP (1) @right = 'ownership of ' + QUOTENAME(s.name) + '.' + QUOTENAME(o.name)
    FROM sys.objects o JOIN sys.schemas s ON s.schema_id = o.schema_id
    WHERE o.is_ms_shipped = 0 AND COALESCE(o.principal_id, s.principal_id) IN (SELECT id FROM mine);
SELECT @right;
"""


def write_login_message(right: str) -> str:
    return (
        f"This login can change the database (it has {right}), so Aurora does not use it. Connect with a "
        "login that can only read: the SQL under Create a read-only login for Aurora sets one up."
    )


def write_right(conn) -> Optional[str]:
    """The first right this login has beyond reading, or None. Asked before every run
    as well, since a login's rights can change after it was saved."""
    import pyodbc

    cursor = conn.cursor()
    try:
        cursor.execute(_WRITE_RIGHT)
        row = cursor.fetchone()
        return row[0] if row else None
    except pyodbc.Error as exc:
        raise _query_error(exc) from None
    finally:
        cursor.close()


def probe(target: Target) -> Dict[str, Any]:
    """Sign in and describe the server and what this login may do."""
    import pyodbc

    conn = connect(target, LOGIN_TIMEOUT_SECONDS)
    try:
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(128)),"
                " CAST(SERVERPROPERTY('Edition') AS nvarchar(128))"
            )
            version, edition = cursor.fetchone()
        except pyodbc.Error as exc:
            raise _query_error(exc) from None
        finally:
            cursor.close()
        right = write_right(conn)
    finally:
        conn.close()
    return {"version": version, "edition": edition, "write_right": right}
