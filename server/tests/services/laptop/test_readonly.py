"""What the server will send to a laptop.

A laptop acts with a person's own login, so the rule is narrower than the
read-only rule for the server's own executors: one program, no shell, no flag
that points the login somewhere else.
"""

import pytest

from services.laptop import readonly

ALLOWED = [
    "gcloud projects list",
    "az vm list",
    "aws ecs describe-services --cluster c --services s --profile work",
    "aws s3 ls",
    "aws sts get-caller-identity",
    "aws logs filter-log-events --log-group-name /aws/lambda/x",
    "kubectl get pods -A --context prod",
    "kubectl describe pod x -n y",
    "kubectl logs deploy/x -n y --tail=100",
    "kubectl config current-context",
    "kubectl get --raw /healthz",
    "kubectl rollout history deployment/checkout -n shop --context prod",
    "gh pr list --repo o/r --limit 5",
    "gh pr checks 12 --repo o/r",
    "gh run list --repo o/r -w deploy --limit 5",
    "gh run view 12 --repo o/r --log-failed",
    "gh api repos/o/r/commits",
    "gh auth status",
    "gh status",
]

REFUSED = [
    # writes
    "aws ec2 terminate-instances --instance-ids i-1",
    "kubectl delete pod x",
    "kubectl exec -it x -- sh",
    "kubectl rollout undo deployment/checkout",
    "kubectl rollout restart deployment/checkout",
    "kubectl rollout status deployment/checkout",
    "gh pr merge 12",
    "gh api -X POST repos/o/r/issues",
    "gh api repos/o/r/issues -f title=x",
    "gh api graphql",
    # a shell
    "kubectl get pods | grep x",
    "kubectl get pods; kubectl delete pod x",
    "aws s3 ls > /tmp/x",
    "aws s3 ls && aws s3 rb s3://x",
    "bash -c 'aws s3 ls'",
    # credentials
    "aws ssm get-parameter --name x --with-decryption",
    "aws sts get-session-token",
    "kubectl get secrets",
    "kubectl config view --raw",
    "gh auth token",
    "gh secret list",
    # the login pointed somewhere else
    "aws ecs list-clusters --endpoint-url http://evil",
    "kubectl get pods --kubeconfig /tmp/x",
    "kubectl get pods --server https://evil",
    "kubectl get pods --as admin",
    "aws lambda get-function --function-name f --cli-input-json file:///etc/passwd",
    # a browser
    "gh pr view 12 -w",
    "gh pr view 12 --web",
    # programs the CLI has no rules for
    "curl http://x",
    "terraform plan",
    "docker ps",
    "",
    "   ",
]


@pytest.mark.parametrize("command", ALLOWED)
def test_a_read_may_be_sent(command):
    assert readonly.rejection(command) == ""


@pytest.mark.parametrize("command", REFUSED)
def test_anything_else_is_refused_with_a_reason(command):
    assert readonly.rejection(command) != ""


def test_gh_workflow_flag_is_not_mistaken_for_the_browser_flag():
    # -w names a workflow for `gh run list` and opens a browser everywhere else.
    assert readonly.rejection("gh run list --repo o/r -w deploy") == ""
    assert "browser" in readonly.rejection("gh run view 3 --repo o/r -w")


def test_the_reason_names_what_to_do_instead_of_a_pipe():
    assert "no shell" in readonly.rejection("kubectl get pods | wc -l")


def test_argv_is_split_without_a_shell():
    assert readonly.to_argv("aws logs filter-log-events --filter-pattern 'ERROR timeout'") == [
        "aws", "logs", "filter-log-events", "--filter-pattern", "ERROR timeout",
    ]
