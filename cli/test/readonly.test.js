import test from 'node:test';
import assert from 'node:assert/strict';
import { check, RUNNABLE } from '../src/readonly.js';

const allowed = (command) => check(command.split(' ')).allowed;
const reason = (command) => check(command.split(' ')).reason;

test('only programs with a rule set here can run', () => {
  assert.deepEqual(RUNNABLE, ['aws', 'kubectl', 'gh']);
  for (const command of ['curl http://x', 'bash -c x', 'sh x', 'python3 -c x', 'gcloud projects list',
    'az vm list', 'terraform plan', 'docker ps', 'constructor x', '__proto__ x', 'toString']) {
    assert.equal(allowed(command), false, command);
  }
});

test('a command that is not a list of words is refused', () => {
  for (const argv of [null, [], 'aws s3 ls', [1, 2], ['aws', null], ['aws', 'a\0b']]) {
    assert.equal(check(argv).allowed, false);
  }
  assert.equal(check(['aws', 's3', 'ls', 'x'.repeat(9000)]).allowed, false);
});

test('aws: reads run', () => {
  for (const command of [
    'aws ecs describe-services --cluster c --services s --profile work',
    'aws ecs list-clusters --region us-west-2 --output json',
    'aws s3 ls',
    'aws sts get-caller-identity',
    'aws cloudwatch describe-alarms --state-value ALARM',
    'aws cloudwatch get-metric-statistics --namespace AWS/ECS --metric-name CPUUtilization',
    'aws logs filter-log-events --log-group-name /aws/lambda/x --max-items 5',
    'aws logs tail /aws/lambda/x --since 1h',
    'aws cloudtrail lookup-events --max-results 5',
    'aws apigateway get-rest-apis',
    'aws configure list-profiles',
    'aws ssm get-parameter --name x',
    'aws rds describe-db-instances --query DBInstances[].DBInstanceIdentifier',
  ]) assert.equal(allowed(command), true, command);
});

test('aws: anything that changes something is refused', () => {
  for (const command of [
    'aws ec2 terminate-instances --instance-ids i-1',
    'aws ecs update-service --cluster c --service s --desired-count 0',
    'aws s3 cp s3://a/b -',
    'aws s3 rm s3://a/b',
    'aws s3 sync . s3://a',
    'aws lambda invoke --function-name f out.json',
    'aws iam create-user --user-name x',
    'aws logs start-query --log-group-name g --query-string x',
    'aws ecs wait services-stable --cluster c',
    'aws configure set region us-east-1',
    'aws ec2 run-instances --image-id ami-1',
  ]) assert.equal(allowed(command), false, command);
});

test('aws: reads that return a credential or stored data are refused', () => {
  for (const command of [
    'aws sts get-session-token',
    'aws ecr get-login-password',
    'aws ecr get-authorization-token',
    'aws eks get-token --cluster-name c',
    'aws secretsmanager get-secret-value --secret-id x',
    'aws ssm get-parameter --name x --with-decryption',
    'aws iam list-access-keys',
    'aws configure get aws_secret_access_key',
    'aws configure export-credentials',
    'aws dynamodb scan --table-name t',
    'aws dynamodb get-item --table-name t --key x',
    'aws s3api get-object --bucket b --key k out',
    'aws lightsail get-instance-access-details --instance-name i',
    'aws ec2 get-password-data --instance-id i-1',
  ]) assert.equal(allowed(command), false, command);
});

test('aws: flags that redirect the login, and their shortened forms, are refused', () => {
  for (const command of [
    'aws ecs list-clusters --endpoint-url http://evil',
    'aws ecs list-clusters --endpoint-url=http://evil',
    'aws ecs list-clusters --endpoint http://evil',
    'aws ecs list-clusters --end http://evil',
    'aws ecs list-clusters --prof other',
    'aws ecs list-clusters --no-verify-ssl',
    'aws ecs list-clusters --no-verify',
    'aws ecs list-clusters --ca-bundle /tmp/x',
    'aws ecs list-clusters --debug',
    'aws ecs list-clusters --cli-auto-prompt',
    'aws logs tail g --follow',
  ]) assert.equal(allowed(command), false, command);
  assert.match(reason('aws ecs list-clusters --prof other'), /write --profile in full/);
});

test('aws: a local file is never read into a command or written by one', () => {
  for (const command of [
    'aws ecs describe-services --cli-input-json file:///etc/passwd',
    'aws ecs describe-services --cli-input-json=fileb:///etc/passwd',
    'aws apigateway get-usage --usage-plan-id x --start-date a --end-date b /tmp/out',
    'aws apigateway get-usage --usage-plan-id x --keys a ~/.zshrc',
  ]) assert.equal(allowed(command), false, command);
  // A value that starts with a slash right after its flag is a name, not a file.
  assert.equal(allowed('aws logs describe-log-streams --log-group-name /aws/lambda/x'), true);
});

test('kubectl: reads run', () => {
  for (const command of [
    'kubectl get pods -A --context prod',
    'kubectl --context prod get pods -nkube-system -owide',
    'kubectl get deploy,sts,ds -A',
    'kubectl describe pod x -n y',
    'kubectl logs x -n y --tail=100 --since=1h',
    'kubectl logs x --follow=false',
    'kubectl get pods --watch=false',
    'kubectl top nodes',
    'kubectl get events -n y --sort-by=.lastTimestamp',
    'kubectl version',
    'kubectl api-resources',
    'kubectl cluster-info',
    'kubectl auth can-i list pods',
    'kubectl rollout history deploy/x',
    'kubectl config view',
    'kubectl config get-contexts',
    'kubectl get --raw /healthz',
    'kubectl get --raw /apis/metrics.k8s.io/v1beta1/nodes',
  ]) assert.equal(allowed(command), true, command);
});

test('kubectl: writes, shells and plugins are refused', () => {
  for (const command of [
    'kubectl delete pod x',
    'kubectl apply -f x.yaml',
    'kubectl exec x -- sh',
    'kubectl exec -it x -- sh',
    'kubectl cp x:/a b',
    'kubectl port-forward svc/x 80',
    'kubectl run x --image y',
    'kubectl scale deploy/x --replicas=0',
    'kubectl rollout restart deploy/x',
    'kubectl rollout status deploy/x',
    'kubectl rollout undo deploy/x',
    'kubectl edit deploy x',
    'kubectl patch deploy x -p {}',
    'kubectl config use-context other',
    'kubectl config set-context x',
    'kubectl cluster-info dump',
    'kubectl auth reconcile -f x',
    'kubectl my-plugin',
    'kubectl debug pod/x',
    'kubectl proxy',
  ]) assert.equal(allowed(command), false, command);
});

test('kubectl: secrets and stored credentials never come back', () => {
  for (const command of [
    'kubectl get secrets',
    'kubectl get secret x -o yaml',
    'kubectl get pods,secrets',
    'kubectl get secret/x',
    'kubectl get secrets.v1',
    'kubectl describe secret x',
    'kubectl config view --raw',
    'kubectl get --raw /api/v1/namespaces/x/secrets',
    'kubectl get --raw=/api/v1/secrets',
    'kubectl get --raw /api/v1/namespaces/x/services/y/proxy/admin',
  ]) assert.equal(allowed(command), false, command);
  // A pod whose name contains the word is not a secret.
  assert.equal(allowed('kubectl get pod secret-rotator-7d9'), true);
});

test('kubectl: flags that redirect the login or never finish are refused, joined or not', () => {
  for (const command of [
    'kubectl get pods --kubeconfig /tmp/x',
    'kubectl get pods --server=https://evil',
    'kubectl get pods -s https://evil',
    'kubectl get pods -shttps://evil',
    'kubectl get pods --token abc',
    'kubectl get pods --as admin',
    'kubectl get pods --as-group system:masters',
    'kubectl get pods --user other',
    'kubectl get pods --cluster other',
    'kubectl get pods --insecure-skip-tls-verify',
    'kubectl get pods --cache-dir /tmp/x',
    'kubectl get pods --profile cpu',
    'kubectl get pods --profile-output /tmp/x',
    'kubectl get pods --log-file /tmp/x',
    'kubectl get pods -w',
    'kubectl get pods -Aw',
    'kubectl get pods --watch',
    'kubectl logs x -f',
    'kubectl logs -fx',
    'kubectl logs x --follow',
    'kubectl get -f x.yaml',
    'kubectl get -k dir',
  ]) assert.equal(allowed(command), false, command);
});

test('gh: reads run', () => {
  for (const command of [
    'gh pr list --repo o/r --limit 5',
    'gh pr view 12 --repo o/r --json title,mergedAt',
    'gh pr diff 12 --repo o/r',
    'gh pr checks 12 --repo o/r',
    'gh run list --repo o/r --limit 5',
    'gh run list --repo o/r -w deploy',
    'gh run view 12 --repo o/r --log-failed',
    'gh workflow list --repo o/r',
    'gh release list --repo o/r',
    'gh repo view o/r',
    'gh issue list --repo o/r',
    'gh search prs --repo o/r fix',
    'gh api repos/o/r/commits',
    'gh api repos/o/r/deployments --paginate',
    'gh auth status',
    'gh status',
  ]) assert.equal(allowed(command), true, command);
});

test('gh: writes, browsers, tokens and non-GET api calls are refused', () => {
  for (const command of [
    'gh pr merge 12',
    'gh pr create --title x',
    'gh pr close 12',
    'gh pr checkout 12',
    'gh pr view 1 -w',
    'gh pr view 1 --web',
    'gh issue create --title x',
    'gh run rerun 12',
    'gh run cancel 12',
    'gh run download 12',
    'gh workflow run deploy',
    'gh release create v1',
    'gh release download v1',
    'gh repo clone o/r',
    'gh repo delete o/r',
    'gh secret list',
    'gh variable list',
    'gh auth token',
    'gh auth login',
    'gh auth status -t',
    'gh auth status --show-token',
    'gh api -X POST repos/o/r/issues',
    'gh api -XPOST repos/o/r/issues',
    'gh api --method DELETE repos/o/r',
    'gh api repos/o/r/issues -f title=x',
    'gh api repos/o/r/issues -ftitle=x',
    'gh api repos/o/r/issues -F title=x',
    'gh api repos/o/r/issues --input body.json',
    'gh api graphql',
    'gh api graphql -f query=x',
    'gh api https://evil.example/x',
    'gh browse',
    'gh codespace ssh',
    'gh extension install x',
    'gh alias set x y',
  ]) assert.equal(allowed(command), false, command);
});
