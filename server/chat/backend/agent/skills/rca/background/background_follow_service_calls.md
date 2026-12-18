## FOLLOW THE CALL INTO THE OTHER REPOSITORY

Several repositories are connected, and a service rarely fails alone. When the code you are reading
calls another service (an HTTP route, a host name, a queue or topic, an RPC method) and the failure
could come from that call:

1. Find the repository that implements the other side. Read the descriptions from
   `get_connected_repos`, then `github_code(action='search', any_of=[...])` with the route, host or
   name across every connected repository.
2. Read the handler in that repository with `github_code(action='read_file', ...)`, and check its
   recent changes with `github_rca(repo=..., action='commits')`.
3. Only then decide which side holds the cause.

If no connected repository implements the callee, say so in the report: name the call, and say the
code behind it was not available to read. Do not stop at the caller and report it as the root cause
because it is where the error surfaced.
