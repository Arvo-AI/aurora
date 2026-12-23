---
name: sqlserver
id: sqlserver
description: "SQL Server: run the queries an admin approved, by name, against a connected database"
category: database
connection_check:
  method: is_connected_function
  module: chat.backend.agent.tools.sqlserver_tool
  function: is_sqlserver_connected
tools:
  - sqlserver_list_queries
  - sqlserver_run_query
index: "SQL Server approved queries -- blocking, waits, sessions, job and table state, as the admin saved them"
rca_priority: 30
allowed-tools: sqlserver_list_queries, sqlserver_run_query
metadata:
  author: aurora
  version: "1.0"
---

# SQL Server

Only queries an admin approved can run, and every run is rolled back when it ends, so changes it makes in the database are not kept. There is no way to send other SQL, and you must not try to work around that (for example with a terminal tool or a client program). If no approved query answers the question, say so and name the query an admin would need to add, with what it should return.

## Running a query

1. `sqlserver_list_queries()` lists the databases this user may query and every approved query, with its description and parameters. It makes no call to SQL Server.
2. Pick the query whose description matches the question. Do not guess a name; use one from the list.
3. `sqlserver_run_query(query='NAME', database='DATABASE', params={'name': 'value'})`. Pass `database` when more than one is listed. Give every parameter the query lists, and only those. Values are passed as text; SQL Server converts them.

## Showing the result

- Show the rows as a table, with the column names the query returned.
- When the result has `truncated: true`, say that more rows matched than are shown, and quote the `note`.
- Name the database the rows came from.
- An error with `code` `TIMEOUT` means the query ran past the database's time limit. Say so; do not retry it in a loop.
- `CONNECTOR_DENIED` means this person's team was not granted that database. Tell them to ask an admin; do not suggest another way in.

## During an investigation

Run an approved query when it reads state that bears on the incident (blocking sessions, waits, a failing job). Every run is recorded in the audit log with the person, the SQL, the database, the duration and the row count, so run only what the investigation needs.
