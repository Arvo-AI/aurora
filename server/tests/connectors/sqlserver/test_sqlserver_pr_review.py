"""SQL Server tools are not given to a PR review: the pull request's text steers that
agent, and the summary it writes is posted back to the pull request."""

from pathlib import Path

CLOUD_TOOLS = Path(__file__).resolve().parents[3] / "chat" / "backend" / "agent" / "tools" / "cloud_tools.py"


def test_pr_reviews_do_not_get_the_sql_server_tools():
    gates = [line for line in CLOUD_TOOLS.read_text().splitlines() if "if sqlserver_connected" in line]
    assert len(gates) == 1
    assert "not is_pr_review" in gates[0]
