---
name: postgres
id: postgres
description: "The organisation's own PostgreSQL database, read-only: what the product recorded, for which customer, how many and since when"
category: data
connection_check:
  method: is_connected_function
  module: chat.backend.agent.tools.postgres_tool
  function: is_postgres_connected
tools:
  - query_postgres
index: "Product database (PostgreSQL), read-only -- what happened for which customer, counts over time, the state the application itself recorded"
rca_priority: 4
allowed-tools: query_postgres
metadata:
  author: aurora
  version: "1.0"
---

# PostgreSQL Database (read-only)

## Overview
The organisation connected one of its own PostgreSQL databases. It holds what the product
itself recorded: who the customers are, what was done for each of them, and when. Logs and
metrics say whether a system is up. This says whether it is working for a particular customer.

Use it when the question is about outcomes: "did every customer get X today", "which accounts
stopped getting Y", "how many Z since Monday". A service can be healthy in every log and still
have done nothing for one customer, because a rule skipped their work. Only the data shows that.

## Instructions

### Tool
`query_postgres(sql=QUERY, max_rows=N)`

One read-only query per call: a single `SELECT`, or `WITH ... SELECT`. A second statement, a
write, or a function that does more than read is refused. The session is read-only and each
query is stopped after 15 seconds.

### Finding your way around
You do not know the tables. Look before you query:
- Tables: `SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' ORDER BY 1`
- Columns: `SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'T' ORDER BY ordinal_position`
- A few rows: `SELECT * FROM T ORDER BY <time column> DESC LIMIT 5`
- The values a column takes: `SELECT col, count(*) FROM T WHERE <time column> >= now() - interval '7 days' GROUP BY 1 ORDER BY 2 DESC`

Check memory first: a note may already say which table holds what.

### Keeping a query cheap
- Always filter on a time column. Count and group rather than list.
- Compare periods in one query: `count(*) FILTER (WHERE t >= now() - interval '1 day')` beside the same for the days before.
- A column typed `timestamp without time zone` usually holds UTC. Say which zone a time is in when you report it.

### Reading the result
- An empty result is a finding only when the same query returns rows for a period you know had activity. Run that comparison before you conclude that nothing happened.
- A table protected by row-level security can return no rows without an error. If a table that must have data looks empty, say so and do not conclude from it.
- Rows are capped. When the result says there were more, aggregate instead.

### A monitor on the database
`save_detection_check` takes `provider: "postgres"` and the query as `command`. Shape it to one
number that is healthy at a known value (`expect: "number"`), or to the rows that are wrong
(`expect: "lines"`, healthy `eq 0`). Use `{from}` and `{to}` with `window_seconds` so no time
goes unread, for example:
`SELECT count(*) FROM jobs WHERE status = 'failed' AND finished_at >= '{from}' AND finished_at < '{to}'`
