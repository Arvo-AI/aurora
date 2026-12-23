"""What the approved-query editor accepts."""

import pytest

from connectors.sqlserver_connector import queries


def test_a_column_named_like_commit_is_not_refused():
    assert queries.clean({"name": "ok", "sql": "SELECT committed_at FROM t"})["sql"] == "SELECT committed_at FROM t"


@pytest.mark.parametrize("sql", [
    "SELECT 'commit' AS word",
    "SELECT [commit] FROM t",
    'SELECT "commit" FROM t',
    "SELECT 1 -- run after the commit job",
    "SELECT 1 /* implicit_transactions and commit */",
    "SELECT 'it''s a commit' AS note",
    "EXEC dbo.sp_WhoIsActive @filter = @session",
    "DECLARE @rc int; EXEC @rc = dbo.check_backups @days = @days; SELECT @rc",
    "SELECT 1 AS sp_executesql",
    "SELECT [sp_executesql] FROM t",
    "SELECT * FROM sys.dm_exec_requests",
])
def test_commit_as_text_or_a_name_is_not_refused(sql):
    assert queries.clean({"name": "ok", "sql": sql})["sql"] == sql


def test_unclosed_quotes_and_comments_are_read_in_linear_time():
    import time

    start = time.monotonic()
    for sql in ("'" * (queries.MAX_SQL - 1), "[]]" * 6000, "/*" * 10000, "'a'" * 6000 + "'"):
        with pytest.raises(queries.InvalidInput):
            queries._code_only(sql)
    assert time.monotonic() - start < 1


def test_a_query_is_cleaned_and_its_parameters_lose_the_at_sign():
    fields = queries.clean({"name": " blocking-sessions ", "description": " Who blocks ", "sql": "SELECT 1",
                            "params": ["@session_id", " min_wait ", ""]})
    assert fields == {"name": "blocking-sessions", "description": "Who blocks", "sql": "SELECT 1",
                      "params": ["session_id", "min_wait"], "databases": []}


def test_a_query_can_be_limited_to_databases():
    fields = queries.clean({"name": "ok", "sql": "SELECT 1", "databases": ["a:1433/x", "b:1433/y", "a:1433/x"]})
    assert fields["databases"] == ["a:1433/x", "b:1433/y"]
    assert queries.runs_on(fields, "b:1433/y")
    assert not queries.runs_on(fields, "c:1433/z")
    assert queries.runs_on({"databases": []}, "c:1433/z")


@pytest.mark.parametrize("payload, fragment", [
    ({"name": "", "sql": "SELECT 1"}, "Name"),
    ({"name": "x;drop", "sql": "SELECT 1"}, "Name"),
    ({"name": "ok", "sql": "   "}, "SQL is required"),
    ({"name": "ok", "sql": "SELECT 1", "params": ["1st"]}, "Parameter 1st"),
    ({"name": "ok", "sql": "SELECT 1", "params": ["id", "ID"]}, "listed twice"),
    ({"name": "ok", "sql": "SELECT 1", "params": "id"}, "list of names"),
    ({"name": "ok", "sql": "SELECT 1", "params": [f"p{i}" for i in range(11)]}, "Up to 10"),
    # Refused at the eleventh name, before the rest are looked at.
    ({"name": "ok", "sql": "SELECT 1", "params": [f"p{i}" for i in range(10)] + ["1st"] * 20_000}, "Up to 10"),
    # The compile check relies on NOEXEC staying on.
    ({"name": "ok", "sql": "SET NOEXEC OFF; DELETE FROM orders"}, "NOEXEC"),
    ({"name": "ok", "sql": "set /**/ NoExec off; select 1"}, "NOEXEC"),
    # Each run is rolled back; these would keep a change.
    ({"name": "ok", "sql": "UPDATE t SET x = 1; COMMIT"}, "cannot COMMIT"),
    ({"name": "ok", "sql": "SET IMPLICIT_TRANSACTIONS OFF; DELETE FROM t"}, "cannot COMMIT"),
    # ANSI_DEFAULTS OFF turns implicit transactions off as well.
    ({"name": "ok", "sql": "SET ANSI_DEFAULTS OFF; DELETE FROM t"}, "cannot COMMIT"),
    ({"name": "ok", "sql": "SELECT 'it''s'; COMMIT -- done"}, "cannot COMMIT"),
    ({"name": "ok", "sql": "SELECT [a]]b]; COMMIT"}, "cannot COMMIT"),
    ({"name": "ok", "sql": "SELECT 1 /* note */ COMMIT"}, "cannot COMMIT"),
    # Read as SQL Server reads them, a stray quote cannot hide what follows.
    ({"name": "ok", "sql": "UPDATE t SET x = 1; SELECT [a]]'b]; COMMIT"}, "cannot COMMIT"),
    ({"name": "ok", "sql": "SELECT \"a\"\"'b\"; COMMIT"}, "cannot COMMIT"),
    ({"name": "ok", "sql": "UPDATE t SET x = 1; /* outer /* inner */ ' */ COMMIT; SELECT 1"}, "comment inside"),
    ({"name": "ok", "sql": "SELECT 'open; COMMIT"}, "not closed"),
    # SQL built at run time could run a parameter, or a COMMIT spelled in pieces.
    ({"name": "ok", "sql": "EXEC(@payload)"}, "from a string or a variable"),
    ({"name": "ok", "sql": "EXECUTE (N'COMM' + N'IT')"}, "from a string or a variable"),
    ({"name": "ok", "sql": "DECLARE @s nvarchar(max) = @q; exec @s"}, "from a string or a variable"),
    ({"name": "ok", "sql": "EXEC sp_executesql @payload"}, "from a string or a variable"),
    ({"name": "ok", "sql": "EXEC sys.sp_executesql N'SELECT ' + @col"}, "from a string or a variable"),
    ({"name": "ok", "sql": "EXEC sys.[sp_executesql] @payload"}, "from a string or a variable"),
    ({"name": "ok", "sql": "EXEC [sys].[sp_executesql] @payload"}, "from a string or a variable"),
    ({"name": "ok", "sql": "DECLARE @h int; EXEC sp_prepexec @h OUTPUT, NULL, @payload"}, "from a string or a variable"),
    ({"name": "ok", "sql": "DECLARE @h int; EXEC sys.sp_cursoropen @h OUTPUT, @payload"}, "from a string or a variable"),
    ({"name": "ok", "sql": "sp_prepare @h OUTPUT, NULL, @payload"}, "from a string or a variable"),
    ({"name": "ok", "sql": 'EXEC master . sys . "sp_executesql" @payload'}, "from a string or a variable"),
    ({"name": "ok", "sql": "/* first */ sp_executesql @payload"}, "from a string or a variable"),
    ({"name": "ok", "sql": "/*" + "x" * 1000 + "*/ master..sp_executesql @payload"}, "from a string or a variable"),
    ({"name": "ok", "sql": "DECLARE @rc int; EXEC @rc = @proc"}, "from a string or a variable"),
    # A literal could carry a COMMIT this check cannot see.
    ({"name": "ok", "sql": "EXEC ('UPDATE t SET x = 1; COMMIT')"}, "from a string or a variable"),
    ({"name": "ok", "sql": "EXEC sp_executesql N'UPDATE t SET x = 1; COMMIT'"}, "from a string or a variable"),
    ({"name": "ok", "sql": "EXEC sp_MSforeachdb @payload"}, "from a string or a variable"),
    ({"name": "ok", "sql": "EXEC master.dbo.xp_cmdshell @payload"}, "from a string or a variable"),
    ({"name": "ok", "sql": "EXEC msdb.dbo.sp_add_jobstep @job_name = @j, @command = @payload"}, "from a string or a variable"),
    # A quoted name with a character that is not a letter is still one name.
    ({"name": "ok", "sql": "EXEC [my-db].sys.sp_executesql @payload"}, "from a string or a variable"),
    ({"name": "ok", "sql": 'EXEC [my db]."sys".sp_executesql @payload'}, "from a string or a variable"),
    # SQL Server ends a -- comment at a carriage return as well.
    ({"name": "ok", "sql": "SELECT 1 -- note\rCOMMIT"}, "cannot COMMIT"),
    ({"name": "ok", "sql": "SELECT 1 -- note\r\nCOMMIT"}, "cannot COMMIT"),
    ({"name": "ok", "sql": "SELECT 1 -- note\nCOMMIT"}, "cannot COMMIT"),
    ({"name": "ok", "sql": "SELECT 1", "databases": "a:1433/x"}, "Databases"),
    ({"name": "ok", "sql": "SELECT 1", "databases": [""]}, "Databases"),
    ({"name": "ok", "sql": "SELECT 1 /* open COMMIT"}, "not closed"),
    ({"name": "ok", "sql": "SELECT [open COMMIT"}, "not closed"),
])
def test_bad_fields_say_what_to_fix(payload, fragment):
    with pytest.raises(queries.InvalidInput) as raised:
        queries.clean(payload)
    assert fragment in raised.value.message
