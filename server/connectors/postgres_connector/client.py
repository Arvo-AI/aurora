"""Read-only access to a PostgreSQL database someone connected.

Aurora reads a customer's database to answer a question ("did every customer
get a review today?") and to run a monitor on it. It never has a reason to
change one, so this module cannot. Three things stand in the way of a write,
each enough by itself:

    the statement   One SELECT (or WITH ... SELECT) and nothing else. Anything
                    that is not, a second statement, a data-changing clause or
                    a function with side effects, is refused before it is sent.
    the session     Opened read-only. The server then refuses a write whatever
                    the statement says.
    the limits      A time limit set on the server, and a cap on rows and on
                    characters, so a wide table cannot stall the database or
                    flood the model.

The person connecting is asked for a user that can only read as well, and a
superuser is refused: a superuser can reach files and programs on the server
through functions, which no session setting takes away.

Where Aurora may connect is decided the way it is for a customer's own MCP
server (connectors/mcp_connector/net.py): never loopback or link-local, and a
private address only where the install allows private targets. The connection
is then made to the address that was checked, not to the name again.
"""

import ipaddress
import json
import logging
import math
import re
import socket
import time
from datetime import date, datetime, time as clock_time, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

PROVIDER = "postgres"

DEFAULT_PORT = 5432
SSL_MODES = ("disable", "prefer", "require", "verify-ca", "verify-full")
DEFAULT_SSL_MODE = "prefer"

CONNECT_TIMEOUT_SECONDS = 8
DEFAULT_TIMEOUT_SECONDS = 15
MAX_TIMEOUT_SECONDS = 30
DEFAULT_MAX_ROWS = 100
MAX_ROWS_CEILING = 500
MAX_STATEMENT_CHARS = 8000
# Under the size at which a tool's output is handed to a small model to be
# summarised (tool_output_cap.PASS_THROUGH_CHARS): rows have to reach the agent as rows.
MAX_OUTPUT_CHARS = 30_000
MAX_CELL_CHARS = 400

_MAX_NAME = 60
_MAX_HOST = 255
_MAX_IDENTIFIER = 63
_MAX_PASSWORD = 512
_LOCK_TIMEOUT_MS = 2000


class PostgresError(Exception):
    """Something the person or the agent can act on.

    The message goes to the agent as it is: it needs a database's own words
    to repair a query. *code* names the kind of problem, for a caller that
    must not pass those words on (the connect page, CONNECT_PROBLEMS).
    """

    def __init__(self, message: str, code: str = "failed"):
        super().__init__(message)
        self.code = code


# What the connect page may say when a connection cannot be made. The words are
# Aurora's own: a database's error text can carry addresses and names, and does
# not belong in a web response.
CONNECT_PROBLEMS = {
    "host_not_found": "That host name could not be found.",
    "host_refused": "Aurora does not connect to that address.",
    "auth": "The database refused this user or password.",
    "no_database": "That database does not exist on the server.",
    "ssl": "The connection failed over SSL. Check the SSL mode.",
    "unreachable": "The database did not answer at that host and port.",
    "superuser": (
        "This user is a superuser. Connect with a user that can only read, "
        "for example one that was granted pg_read_all_data."
    ),
    "failed": "Could not connect to the database.",
}


# ---- the connection's settings ------------------------------------------------

def read_settings(raw: Any) -> tuple:
    """(settings as stored, '') or (None, which one is wrong). Never raises."""
    if not isinstance(raw, dict):
        return None, "Connection details are missing."
    text = {}
    for key, label, limit, required in (
        ("host", "Host", _MAX_HOST, True), ("database", "Database", _MAX_IDENTIFIER, True),
        ("user", "User", _MAX_IDENTIFIER, True), ("name", "Name", _MAX_NAME, False),
    ):
        value = raw.get(key)
        value = value.strip() if isinstance(value, str) else ""
        if required and not value:
            return None, "%s is required." % label
        if len(value) > limit:
            return None, "%s must be at most %d characters." % (label, limit)
        text[key] = value
    host = text["host"]
    if any(c.isspace() for c in host) or "/" in host or "@" in host:
        return None, "Host must be a host name or an IP address."
    port = raw.get("port", DEFAULT_PORT)
    # isdecimal, and ASCII: isdigit also says yes to "²", which int() then refuses.
    if isinstance(port, str) and port.strip().isascii() and port.strip().isdecimal():
        port = int(port.strip())
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        return None, "Port must be a number between 1 and 65535."
    password = raw.get("password")
    if not isinstance(password, str) or not password:
        return None, "Password is required."
    if len(password) > _MAX_PASSWORD:
        return None, "Password must be at most %d characters." % _MAX_PASSWORD
    sslmode = raw.get("sslmode") or DEFAULT_SSL_MODE
    if sslmode not in SSL_MODES:
        return None, "SSL mode must be one of: %s." % ", ".join(SSL_MODES)
    return {
        "name": text["name"] or text["database"],
        "host": host,
        "port": port,
        "database": text["database"],
        "user": text["user"],
        "password": password,
        "sslmode": sslmode,
    }, ""


def clean_settings(raw: Any) -> Dict[str, Any]:
    """The settings as stored, or PostgresError saying which one is wrong."""
    settings, problem = read_settings(raw)
    if settings is None:
        raise PostgresError(problem, "settings")
    return settings


def _allowed_address(host: str, port: int) -> str:
    """One address of *host* Aurora may connect to. Every address it resolves to must pass."""
    from connectors.mcp_connector.net import allow_private_targets

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise PostgresError("The host name %s could not be found." % host, "host_not_found") from None
    private_ok = allow_private_targets()
    chosen = ""
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise PostgresError(
                "%s resolves to %s, which Aurora does not connect to." % (host, ip), "host_refused")
        if ip.is_private and not private_ok:
            raise PostgresError(
                "%s resolves to the internal address %s, which this install does not connect to." % (host, ip),
                "host_refused",
            )
        chosen = chosen or str(ip)
    if not chosen:
        raise PostgresError("The host name %s could not be found." % host, "host_not_found")
    return chosen


# ---- the statement --------------------------------------------------------------

_CHANGES_DATA = re.compile(r"\b(insert|update|delete|merge|into)\b")
# Callable from a SELECT, and each does something a read should not: stall the
# server, signal other sessions, take locks, change settings, reach the server's
# files, move a sequence, or talk to another database.
_SIDE_EFFECT_FUNCTION = re.compile(
    r"\b(pg_sleep\w*|pg_terminate_backend|pg_cancel_backend|pg_advisory\w*|pg_try_advisory\w*"
    r"|set_config|pg_reload_conf|pg_rotate_logfile|pg_switch_wal|pg_create_restore_point|pg_promote"
    r"|pg_read_file|pg_read_binary_file|pg_ls_\w+|pg_stat_file|pg_stat_reset\w*|lo_\w+|dblink\w*"
    r"|pg_notify|nextval|setval|pg_logical_\w+|pg_replication_\w+|pg_drop_replication_slot"
    r"|pg_create_\w*replication_slot|query_to_xml\w*|table_to_xml\w*|database_to_xml\w*"
    r"|pg_export_snapshot|pg_file_\w+)\s*\("
)


# What _bare returns for a statement that spells a name with Unicode escapes.
ESCAPED_NAME = ("", "")


def _bare(sql: str) -> Optional[tuple]:
    """*sql* with comments and literals blanked, twice: (keywords, calls). None if unbalanced.

    `keywords` has quoted identifiers blanked too, so a column named "update"
    is not read as the keyword. `calls` keeps their names, so "pg_sleep"(5) is
    still seen as a call to pg_sleep.
    """
    keywords, calls = [], []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if sql.startswith("--", i):
            end = sql.find("\n", i)
            i = n if end < 0 else end
            continue
        if sql.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if sql.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif sql.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            if depth:
                return None
            keywords.append(" ")
            calls.append(" ")
            continue
        if ch == "'":
            escapes = i > 0 and sql[i - 1] in "eE" and (i < 2 or not (sql[i - 2].isalnum() or sql[i - 2] == "_"))
            i += 1
            while i < n:
                if escapes and sql[i] == "\\":
                    i += 2
                elif sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                    else:
                        break
                else:
                    i += 1
            if i >= n:
                return None
            i += 1
            keywords.append(" '' ")
            calls.append(" '' ")
            continue
        if ch == '"':
            if sql[max(0, i - 2):i].lower() == "u&":
                # U&"pg\\005fsleep" is decoded by the database, after this check has
                # read it as some other name. Nothing Aurora writes needs one.
                return ESCAPED_NAME
            end = i + 1
            while end < n:
                if sql[end] == '"':
                    if end + 1 < n and sql[end + 1] == '"':
                        end += 2
                        continue
                    break
                end += 1
            if end >= n:
                return None
            keywords.append(' "" ')
            calls.append(sql[i + 1:end].replace('""', '"').lower())
            i = end + 1
            continue
        if ch == "$":
            tag = re.match(r"\$([A-Za-z_][A-Za-z_0-9]*)?\$", sql[i:])
            if tag:
                close = sql.find(tag.group(0), i + len(tag.group(0)))
                if close < 0:
                    return None
                i = close + len(tag.group(0))
                keywords.append(" '' ")
                calls.append(" '' ")
                continue
        keywords.append(ch.lower())
        calls.append(ch.lower())
        i += 1
    return "".join(keywords), "".join(calls)


def statement_problem(sql: Any) -> str:
    """Why *sql* is not one read-only query, or ''."""
    if not isinstance(sql, str) or not sql.strip():
        return "the query is empty"
    if len(sql) > MAX_STATEMENT_CHARS:
        return "the query is longer than %d characters" % MAX_STATEMENT_CHARS
    if "\x00" in sql:
        return "the query contains a character a database cannot take"
    bare = _bare(sql)
    if bare is None:
        return "a quote or a comment in the query is not closed"
    if bare is ESCAPED_NAME:
        return "a name is written with Unicode escapes (U&\"...\"): write it plainly"
    keywords, calls = bare
    body = keywords.strip()
    if body.endswith(";"):
        body = body[:-1].rstrip()
    if ";" in body:
        return "it must be one statement: remove everything after the first ';'"
    first = re.match(r"[\s(]*([a-z_]+)", body)
    if not first or first.group(1) not in ("select", "with"):
        return "it must be a SELECT (or WITH ... SELECT): Aurora only reads this database"
    changes = _CHANGES_DATA.search(body)
    if changes:
        return "'%s' changes or creates data: Aurora only reads this database" % changes.group(1).upper()
    call = _SIDE_EFFECT_FUNCTION.search(calls)
    if call:
        return "the function %s does more than read" % call.group(1)
    return ""


# ---- running it -----------------------------------------------------------------

def _connect(settings: Dict[str, Any], timeout_seconds: int):
    import psycopg2

    address = _allowed_address(settings["host"], settings["port"])
    statement_ms = timeout_seconds * 1000
    parameters = dict(
        host=settings["host"], hostaddr=address, port=settings["port"], dbname=settings["database"],
        user=settings["user"], password=settings["password"], sslmode=settings["sslmode"],
        connect_timeout=CONNECT_TIMEOUT_SECONDS, application_name="aurora-read-only",
    )
    limits = "-c default_transaction_read_only=on -c statement_timeout=%d -c lock_timeout=%d" % (
        statement_ms, _LOCK_TIMEOUT_MS)
    try:
        conn = psycopg2.connect(options=limits, **parameters)
    except psycopg2.OperationalError as refused:
        # A pooler in front of the database (PgBouncer) refuses startup options.
        if "unsupported startup parameter" not in str(refused).lower():
            raise
        conn = psycopg2.connect(**parameters)
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = %s", (statement_ms,))
            cur.execute("SET lock_timeout = %s", (_LOCK_TIMEOUT_MS,))
        conn.commit()
    conn.set_session(readonly=True, autocommit=False)
    return conn


def _connection_code(failed: Exception) -> str:
    """Which kind of connection problem a driver error is: a key of CONNECT_PROBLEMS."""
    said = str(failed).lower()
    if ("password authentication failed" in said or "pg_hba.conf" in said
            or ("role" in said and "does not exist" in said)):
        return "auth"
    if "database" in said and "does not exist" in said:
        return "no_database"
    if "ssl" in said:
        return "ssl"
    return "unreachable"


def _plain(error: Exception) -> str:
    """A database error as one line with no connection details in it."""
    text = " ".join(str(getattr(error, "pgerror", None) or error).split())
    return text[:300] or type(error).__name__


def _cell(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() and abs(value) < 10 ** 15 else str(value)
    if isinstance(value, (datetime, date, clock_time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "<%d bytes>" % len(bytes(value))
    if isinstance(value, (dict, list)):
        value = json.dumps(value, default=str, sort_keys=True)
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= MAX_CELL_CHARS else text[:MAX_CELL_CHARS] + "..."


def run_query(settings: Dict[str, Any], sql: str, *, max_rows: int = DEFAULT_MAX_ROWS,
              timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS) -> Dict[str, Any]:
    """Run one read-only query. Returns {columns, rows, truncated, elapsed_ms}.

    Raises PostgresError with a message for whoever asked: a refused statement,
    a host Aurora will not connect to, or what the database said.
    """
    import psycopg2

    problem = statement_problem(sql)
    if problem:
        raise PostgresError("Query refused: %s." % problem, "statement")
    max_rows = max(1, min(MAX_ROWS_CEILING, int(max_rows or DEFAULT_MAX_ROWS)))
    timeout_seconds = max(1, min(MAX_TIMEOUT_SECONDS, int(timeout_seconds or DEFAULT_TIMEOUT_SECONDS)))
    started = time.monotonic()
    conn = None
    try:
        conn = _connect(settings, timeout_seconds)
        # A named cursor keeps the result on the server and sends rows as they are
        # asked for. A plain one receives every row first, so a query on a large
        # table would fill this worker's memory before any cap applied.
        with conn.cursor(name="aurora_read") as cur:
            cur.itersize = max_rows + 1
            cur.execute(sql.strip().rstrip(";").rstrip())
            fetched = cur.fetchmany(max_rows + 1)
            columns = [column.name for column in (cur.description or [])]
    except PostgresError:
        raise
    except psycopg2.errors.QueryCanceled:
        raise PostgresError(
            "The query was stopped after %d seconds. Narrow it: filter on a time column, or count "
            "instead of listing." % timeout_seconds, "timeout") from None
    except psycopg2.errors.ReadOnlySqlTransaction:
        raise PostgresError(
            "Query refused: it would change data, and Aurora only reads this database.", "statement") from None
    except psycopg2.OperationalError as failed:
        logger.warning("[Postgres] Could not connect or run: %s", type(failed).__name__)
        raise PostgresError(
            "Could not reach the database: %s" % _plain(failed), _connection_code(failed)) from None
    except psycopg2.Error as failed:
        raise PostgresError("The database refused the query: %s" % _plain(failed), "query") from None
    finally:
        if conn is not None:
            # Nothing was written, so a rollback or a close that fails loses nothing:
            # the connection is being thrown away either way.
            for give_up in (conn.rollback, conn.close):
                try:
                    give_up()
                except Exception:
                    logger.debug("[Postgres] Could not tidy up a connection", exc_info=True)

    truncated = len(fetched) > max_rows
    rows: List[List[Any]] = []
    used = 0
    for record in fetched[:max_rows]:
        row = [_cell(value) for value in record]
        used += len(json.dumps(row, default=str))
        if used > MAX_OUTPUT_CHARS:
            if not rows:
                raise PostgresError(
                    "One row of this result is larger than Aurora reads. Select fewer columns, "
                    "or shorter ones.", "too_wide")
            truncated = True
            break
        rows.append(row)
    return {
        "columns": columns, "rows": rows, "truncated": truncated,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }


def as_text(result: Dict[str, Any]) -> str:
    """A result as a monitor reads it: one value, or one line per row."""
    rows = result.get("rows") or []
    if len(rows) == 1 and len(rows[0]) == 1:
        value = rows[0][0]
        return "" if value is None else str(value)
    return "\n".join(" | ".join("" if value is None else str(value) for value in row) for row in rows)


_CAN_WRITE = """
SELECT r.rolsuper,
       r.rolcreatedb OR r.rolcreaterole OR EXISTS (
           SELECT 1 FROM information_schema.table_privileges p
           WHERE p.grantee IN (current_user, 'PUBLIC')
             AND p.privilege_type IN ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE')
             AND p.table_schema NOT IN ('pg_catalog', 'information_schema')),
       current_setting('server_version')
FROM pg_roles r WHERE r.rolname = current_user
"""


def probe(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Connect once and say what was found: {server_version, can_write}.

    Raises PostgresError when the database cannot be reached, or when the user
    is a superuser.
    """
    result = run_query(settings, _CAN_WRITE, max_rows=1, timeout_seconds=CONNECT_TIMEOUT_SECONDS)
    row = (result["rows"] or [[False, False, ""]])[0]
    if row[0]:
        raise PostgresError(
            "This user is a superuser. Connect with a user that can only read: "
            "CREATE ROLE aurora_reader LOGIN PASSWORD '...'; GRANT pg_read_all_data TO aurora_reader;",
            "superuser",
        )
    return {"server_version": str(row[2] or ""), "can_write": bool(row[1])}


def try_probe(settings: Dict[str, Any]) -> tuple:
    """(what was found, '') or (None, a key of CONNECT_PROBLEMS). Never raises.

    The connect page answers a browser, so it is told which kind of problem it
    was and words it itself, rather than being handed what the database said.
    """
    try:
        return probe(settings), ""
    except PostgresError as refused:
        code = refused.code
    except Exception:
        logger.exception("[Postgres] Connection test failed unexpectedly")
        code = "failed"
    for known in CONNECT_PROBLEMS:
        if code == known:
            return None, known
    return None, "failed"
