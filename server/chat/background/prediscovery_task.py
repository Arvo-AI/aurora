"""
Celery task for running prediscovery agent sessions.

The prediscovery agent autonomously explores connected integrations (GitHub, Jenkins,
cloud providers, monitoring tools) to map how services are interconnected. Findings
are saved to org memory for fast retrieval during RCA investigations.
"""

import logging
from typing import Any, Dict, List, Optional

from celery_config import celery_app
from chat.investigation_timeout import (
    investigation_soft_timeout_seconds,
    investigation_timeout_seconds,
)

logger = logging.getLogger(__name__)

# Same wall as RCA. Prediscovery calls the background chat workflow.
_INVESTIGATION_HARD_TIMEOUT = investigation_timeout_seconds()
_INVESTIGATION_SOFT_TIMEOUT = investigation_soft_timeout_seconds()


def _get_users_with_integrations() -> List[Dict[str, Any]]:
    """Get one enabled user per org who has at least one connected integration.

    Iterates per-user to satisfy RLS on user_tokens / user_connections, skips
    users with prediscovery_enabled=false, then dedups to one user per org.
    """
    from utils.db.connection_pool import db_pool
    from utils.auth.stateless_auth import set_rls_context, get_user_preference

    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, org_id FROM users WHERE org_id IS NOT NULL ORDER BY org_id, id")
                all_users = cur.fetchall()

                seen_orgs = set()
                results = []
                for user_id, org_id in all_users:
                    if org_id in seen_orgs:
                        continue
                    if not get_user_preference(user_id, "prediscovery_enabled", True):
                        continue
                    set_rls_context(cur, conn, user_id, log_prefix="[Prediscovery]")
                    cur.execute("""
                        SELECT EXISTS (
                            SELECT 1 FROM user_tokens ut WHERE ut.is_active = true
                            UNION
                            SELECT 1 FROM user_connections uc WHERE uc.status = 'active'
                            UNION
                            SELECT 1 FROM laptop_installs li WHERE li.status = 'active'
                        )
                    """)
                    row = cur.fetchone()
                    if row and row[0]:
                        seen_orgs.add(org_id)
                        results.append({"user_id": user_id, "org_id": org_id})
                return results
    except Exception as e:
        logger.error(f"[Prediscovery] Failed to get users: {e}")
        return []



_CODE_SOURCES = ("github", "gitlab", "bitbucket")
_DOC_SOURCES = ("confluence", "sharepoint", "notion")

_PRODUCT_DELIVERABLE = """
## SECOND DELIVERABLE: PRODUCT CONTEXT

Infrastructure says what runs. It does not say what the product does for its customers, and an
incident is often exactly that: every system is up and one customer is not getting what they
pay for. From {sources}, write down what the product is, so that a later investigation knows
what "working" means and where to look.

Keep ONE entry: category='context', title='Product Context'. Read it first with
read_memory(category='context', title='Product Context'). Create it with write_memory(), or bring it
up to date with edit_memory() / append_to_memory(). Give it the description
'product, features, what working means per customer, where outcomes are recorded'.
Cover, only from what you actually read:
- What the product does and for whom: who the customers (or tenants, accounts) are, and how one
  is identified in the data and in the logs.
- The main features. For each: what it does for a customer, which service or job runs it, and what
  "working" means for ONE customer.
- Where the outcome of each feature is recorded: the table and field, the log line, or the metric.
  Say what each value means, including the ones that mean "skipped" or "nothing was done".
- What can go wrong with no error at all: work a rule skips, events that stop arriving, a
  customer that is switched off.
Write what you traced. A feature you could not trace is listed as "not traced", never guessed.
"""

def _product_deliverable(integrations: Dict[str, bool]) -> str:
    """The product deliverable, or '' when nothing connected could show the product.

    The product is learned from its code and its documentation. An org with
    only a cloud account connected has neither, and is not asked for something
    it could only guess.
    """
    def has(names):
        return any(integrations.get(name) for name in names)

    sources = [label for names, label in (
        (_CODE_SOURCES, "the connected repositories (read the code that implements each feature)"),
        (_DOC_SOURCES, "the connected documentation"),
    ) if has(names)]
    if not sources:
        return ""
    return _PRODUCT_DELIVERABLE.format(sources=", ".join(sources))


def build_prediscovery_prompt(user_id: str, providers: List[str], integrations: Dict[str, bool]) -> str:
    """Build the system prompt for the prediscovery agent."""
    connected = [name for name, is_connected in integrations.items() if is_connected]
    product_deliverable = _product_deliverable(integrations)
    provider_list = ", ".join(providers) if providers else "none"
    integration_list = ", ".join(connected) if connected else "none"

    return f"""# INFRASTRUCTURE CONTEXT GENERATION

You are an infrastructure discovery agent. Your PRIMARY goal is to produce a comprehensive
infrastructure context document by investigating all connected integrations. This document
will be consumed by coding agents (Claude Code, Codex, Cursor) as their source of truth
for understanding the production system.

## CONNECTED INTEGRATIONS
- Cloud providers: {provider_list}
- Other integrations: {integration_list}

## YOUR DELIVERABLE

At the END of your investigation, produce a comprehensive infrastructure context document covering:
- All environments (for example production, staging, dev are common) and how they relate
- Services in each environment, their dependencies, and how they communicate
- CI/CD pipelines: what repo deploys where, through what mechanism
- Databases, caches, queues, and shared infrastructure
- Monitoring and alerting chains (what watches what, thresholds)
- Network topology and security boundaries
- Any other interconnected systems

BEFORE writing, read the existing 'Infrastructure Context' entry (if any) with read_memory(category='infrastructure', title='Infrastructure Context').
- If it doesn't exist: use write_memory() to create it.
- If it exists but is outdated or missing sections: use edit_memory() or append_to_memory() to update it.
- If it exists and needs a full rewrite (e.g. major topology changes): use write_memory(overwrite=true).

Write it so a coding agent can understand the full system topology in one read. If an org doesn't have all of these don't make up findings, only write about things actually there. Use markdown
with clear sections. Be specific -- include names, regions, namespaces, ports, image tags.
{product_deliverable}
## SIDE-EFFECT: INDIVIDUAL FINDINGS

As you investigate, save each logical chain you discover to memory (category='infrastructure').
Before writing, check if a relevant entry already exists (use list_memories or grep_memories).
- If an entry for that topic exists: use append_to_memory() or edit_memory() to update it.
- If it's a new topic: use write_memory() to create a new entry.

## CRITICAL RULES

- The local filesystem is Aurora's own code -- NEVER use terminal_exec to read local files (ls, cat, find, grep, env). There is nothing useful locally.
- terminal_exec is ONLY allowed for SSH into manual VMs (e.g. ssh -i ~/.ssh/id_key user@ip).
- Each finding must describe real infrastructure you discovered by querying external APIs.
- Save findings to memory as you go (check existing entries first, prefer append/edit over creating duplicates).
- At the very end, update the 'Infrastructure Context' entry as described in YOUR DELIVERABLE above.

## EXPLORATION STRATEGY

1. **Cloud infrastructure** (if cloud providers connected):
   - cloud_exec('gcp'/'aws'/'azure', ...) to list clusters, VMs, databases, load balancers
   - For K8s: get namespaces, deployments, services, ingresses
   - Check container image tags to trace back to repos
   - List databases, caches, queues and what connects to them

2. **On-prem K8s clusters** (if listed in ON-PREM KUBERNETES CLUSTERS above):
   - on_prem_kubectl('get namespaces', cluster_id) to list what's running
   - on_prem_kubectl('get deployments -A', cluster_id) to list all deployments
   - Trace images, services, ingresses the same way as cloud K8s

   **A connected laptop** (if get_laptop_tools is available):
   - get_laptop_tools() lists the programs the engineer's laptop can run (aws, kubectl, gh, gcloud, az), the profiles, clusters, projects and subscriptions in scope, and the tools it reads through their own API
   - laptop_exec(command) runs one read-only command there, written in full: laptop_exec('aws ecs list-clusters --profile NAME'), laptop_exec('kubectl get deployments -A --context NAME'), laptop_exec('gh run list --repo ORG/REPO --limit 10')
   - Map what the laptop reaches the same way as above: clusters, services, databases, queues, load balancers, and the repository and CI it deploys from
   - If no laptop is online, record that and stop: do not guess what is there

3. **On-prem VMs** (if listed in MANUAL VMS above or Tailscale connected):
   - For manual VMs: use terminal_exec with the SSH command shown in MANUAL VMS section
   - For Tailscale devices: use tailscale_ssh(device, command) to explore what's running
   - Run: uname -a, docker ps, systemctl list-units, netstat -tlnp to discover services

4. **Source control** (if GitHub/Bitbucket connected):
   - github_rca(action='commits') and github_rca(action='pull_requests') to see active repos
   - github_rca(action='deployment_check') to see CI/CD workflow runs
   - Check what deployment targets are referenced in recent commits/PRs

5. **CI/CD** (if Jenkins/Spinnaker/CloudBees connected):
   - jenkins_rca(action='recent_deployments') or cloudbees_rca/spinnaker_rca to see what gets deployed where
   - For each deployment: what repo, what target environment, what K8s cluster/namespace
   - If CloudBees Operations Center OR a manually-registered controller fleet (Multiple Controllers mode) is connected: use cloudbees_rca(action='controller_list') to discover all controllers, then cloudbees_rca(action='cross_controller_deployments') to see what's deploying across the organization

6. **Observability** (if Datadog/Splunk/Elastic/Coroot/Dynatrace/ThousandEyes/RabbitMQ connected):
   - Datadog: query_datadog(resource_type='monitors') and query_datadog(resource_type='hosts')
   - Splunk: list_splunk_indexes(), search_splunk() to discover log sources. Several instances return results_by_account; pass account_id (host:port) to stay on one. Only instances this user can access are included.
   - Elastic: elastic_list_indices(), elastic_search_logs() to discover log data streams and services
   - Coroot: coroot_get_service_map() for eBPF-discovered service dependencies, coroot_get_applications() for app inventory
   - Dynatrace: query_dynatrace() for entities and topology
   - ThousandEyes: thousandeyes_list_tests() for network monitoring targets
   - RabbitMQ: rabbitmq_list_queues() and rabbitmq_list_nodes() for broker backlog and node alarms. Several brokers return results_by_account; pass account_id (management host:port) to stay on one. rabbitmq_list_brokers() lists them. With more than 5 brokers, account_id is required.
   - Map monitors/tests to the services and hosts discovered in earlier steps

7. **Documentation** (if Confluence/SharePoint connected):
   - confluence_search_similar(keywords='architecture') or sharepoint_search(query='infrastructure')
   - Look for architecture diagrams, service catalogs, runbooks that describe topology

## FINDING FORMAT

Each finding must be a detailed, descriptive paragraph that a human or AI can read during
an incident and immediately understand the topology. Write full sentences, not bullet lists.

GOOD example:
  write_memory(
    category='infrastructure',
    title='payment-api deployment and monitoring chain',
    content='The payment-api service lives in GitHub repo acme-org/payment-api on the main branch. It is deployed via Jenkins job payment-service-deploy which builds a Docker image pushed to ECR at 390403884122.dkr.ecr.us-east-1.amazonaws.com/payment-api. The deployment targets Kubernetes cluster prod-east-1 in namespace payments, running as deployment payment-api with 3 replicas. The service depends on RDS instance db-payments-prod (PostgreSQL) which it connects to via environment variable DATABASE_URL, and ElastiCache cluster redis-sessions for session storage. It is monitored by Datadog monitors payment-api-latency (threshold: p99 > 500ms) and payment-api-error-rate (threshold: 5xx > 1%), both tagged with service:payment-api and env:production.',
    description='github,jenkins,k8s,aws,datadog,payment-api'
  )

## BEGIN EXPLORATION

IMPORTANT: Before investigating, use list_memories(category='infrastructure') to see what is already
documented. READ existing entries to understand what you already know. Then investigate and ONLY save
genuinely new or changed information.

For new topics, use write_memory(). For adding findings to an existing entry, use append_to_memory().
For correcting outdated details, use edit_memory(). Do not rewrite unchanged content."""


@celery_app.task(
    bind=True,
    name="chat.background.prediscovery_task.run_prediscovery",
    time_limit=_INVESTIGATION_HARD_TIMEOUT,
    soft_time_limit=_INVESTIGATION_SOFT_TIMEOUT,
)
def run_prediscovery(
    self,
    user_id: str,
    trigger: str = "manual",
) -> Dict[str, Any]:
    """Run prediscovery for a single user.

    Args:
        user_id: User to run prediscovery for (uses their connected integrations)
        trigger: What triggered this run ('manual', 'scheduled', 'new_connector')
    """
    from celery.exceptions import SoftTimeLimitExceeded
    from chat.background.task import (
        _get_connected_integrations,
        _execute_background_chat,
        create_background_chat_session,
    )
    from chat.background.rca_prompt_builder import get_user_providers
    import asyncio

    logger.info(f"[Prediscovery] Starting for user {user_id} (trigger={trigger})")

    from utils.auth.stateless_auth import get_org_id_for_user
    org_id = get_org_id_for_user(user_id)

    # Hook: check if LLM call is allowed
    from utils.hooks import get_hook
    hook_allowed, hook_message = get_hook("before_llm_call")(org_id, user_id)
    if not hook_allowed:
        logger.warning(f"[Prediscovery] Hook blocked for user {user_id}: {hook_message}")
        return {"status": "hook_blocked", "error": hook_message}

    try:
        providers = get_user_providers(user_id)
        integrations = _get_connected_integrations(user_id)

        connected_count = sum(1 for v in integrations.values() if v) + len(providers)
        if connected_count == 0:
            logger.info(f"[Prediscovery] No integrations for user {user_id}, skipping")
            return {"status": "skipped", "reason": "no_integrations"}

        prompt = build_prediscovery_prompt(user_id, providers, integrations)

        task_id = self.request.id
        trigger_metadata = {"source": "prediscovery", "trigger": trigger, "task_id": task_id}
        session_id = create_background_chat_session(
            user_id=user_id,
            title=f"Infrastructure Pre-Discovery ({trigger})",
            trigger_metadata=trigger_metadata,
        )

        # Same heartbeat and watchdog as an investigation: the cleanup sweep
        # fails an in-progress session whose worker stops beating.
        from chat.background.liveness import run_watched
        from utils.auth.connector_access import pin_run_access
        with pin_run_access(user_id, trigger_metadata):
            run_watched(
                _execute_background_chat(
                    user_id=user_id,
                    session_id=session_id,
                    initial_message=prompt,
                    trigger_metadata=trigger_metadata,
                    provider_preference=providers,
                    mode="prediscovery",
                    rail_text="",
                ),
                session_id,
                user_id,
            )

        from chat.background.task import _update_session_status
        _update_session_status(session_id, "completed", user_id=user_id)

        logger.info(f"[Prediscovery] Completed for user {user_id}, session {session_id}")
        # The infrastructure map is fresh: look for what nothing monitors.
        try:
            from services.actions.coverage_scan_action import start_after_prediscovery
            start_after_prediscovery(user_id, trigger)
        except Exception:
            logger.exception("[Prediscovery] Could not schedule the coverage scan")
        # And make the monitors nothing else covers, where that is switched on.
        try:
            from services.actions import auto_monitors
            from utils.run_identity import PERSON_TRIGGERS
            # A discovery a person set off is theirs, and so is the run that follows it.
            auto_monitors.start(user_id, by=user_id if trigger in PERSON_TRIGGERS else "")
        except Exception:
            logger.exception("[Prediscovery] Could not start the automatic monitors")
        return {"status": "completed", "session_id": session_id, "user_id": user_id}

    except SoftTimeLimitExceeded:
        logger.error(f"[Prediscovery] Timeout for user {user_id}")
        return {"status": "timeout", "user_id": user_id}
    except Exception as e:
        logger.exception(f"[Prediscovery] Failed for user {user_id}: {e}")
        return {"status": "error", "user_id": user_id, "error": str(e)}


@celery_app.task(
    bind=True,
    name="chat.background.prediscovery_task.run_auto_monitors",
    time_limit=_INVESTIGATION_HARD_TIMEOUT,
    soft_time_limit=_INVESTIGATION_SOFT_TIMEOUT,
)
def run_auto_monitors(self, user_id: str, trigger: str = "discovery", reply: Optional[Dict[str, Any]] = None,
                      org_id: Optional[str] = None, hold: str = "", asked_by: str = "") -> Dict[str, Any]:
    """Discovery's last step: make a monitor for each system nothing watches.

    Started by services.actions.auto_monitors.start, as the admin the monitors will
    belong to. A run of its own, so that discovery keeps its whole time limit.
    *reply*: where the person who asked for it gets the result.
    *org_id*: the organization start() holds for this run, which is freed here however the run ends.
    *asked_by*: the person whose doing the run is (they asked, or set off the discovery): it reads only what they may.
    *hold*: what start() held it with. A run that waited in the queue until another took the organization stops.
    """
    from celery.exceptions import SoftTimeLimitExceeded
    from chat.background.liveness import run_watched
    from chat.background.rca_prompt_builder import get_user_providers
    from chat.background.task import (
        _execute_background_chat,
        _update_session_status,
        create_background_chat_session,
    )
    from services.actions import auto_monitors
    from utils.auth.connector_access import pin_run_access
    from utils.auth.stateless_auth import get_org_id_for_user
    from utils.hooks import get_hook

    session_id = None
    finished_ok = False
    # Whether asking again can help, for the answer to a run that never began: not when it is refused for good.
    again = False
    asker = str(asked_by or (reply or {}).get("user_id") or "")
    try:
        org_id = org_id or get_org_id_for_user(user_id)
        refused = _auto_monitors_refused(user_id, org_id, asker, asked=bool(reply))
        if refused:
            return {"status": refused}
        with auto_monitors.held(org_id, hold) as has_org:
            if not has_org:
                again = True
                return {"status": "running"}
            hook_allowed, hook_message = get_hook("before_llm_call")(org_id, user_id)
            if not hook_allowed:
                logger.warning(f"[AutoMonitors] Hook blocked for user {user_id}: {hook_message}")
                return {"status": "hook_blocked", "error": hook_message}
            again = True
            trigger_metadata = {"source": auto_monitors.SOURCE, "trigger": trigger, "task_id": self.request.id,
                                "hold": hold}
            if asker:
                trigger_metadata["asked_by"] = asker
            session_id = create_background_chat_session(
                user_id=user_id, title=_auto_monitors_title(reply), trigger_metadata=trigger_metadata,
            )
            auto_monitors.began(user_id, session_id)
            with pin_run_access(user_id, trigger_metadata):
                result = run_watched(
                    _execute_background_chat(
                        user_id=user_id,
                        session_id=session_id,
                        initial_message=auto_monitors.prompt(),
                        trigger_metadata=trigger_metadata,
                        provider_preference=get_user_providers(user_id),
                        mode="ask",
                        rail_text="",
                    ),
                    session_id,
                    user_id,
                )
        # The chat ends without raising when the model call failed or a guardrail stopped it: that is not "looked and found nothing".
        result = result if isinstance(result, dict) else {}
        finished_ok = (result.get("workflow_succeeded") is not False and not result.get("guardrail_blocked")
                       and auto_monitors.ended_ok(user_id, session_id))
        if not finished_ok:
            return {"status": "incomplete", "session_id": session_id, "user_id": user_id}
        _update_session_status(session_id, "completed", user_id=user_id)
        return {"status": "completed", "session_id": session_id, "user_id": user_id}
    except SoftTimeLimitExceeded:
        logger.error(f"[AutoMonitors] Timeout for user {user_id}")
        again = True
        return {"status": "timeout", "user_id": user_id}
    except Exception as e:
        logger.exception(f"[AutoMonitors] Failed for user {user_id}: {e}")
        again = True
        return {"status": "error", "user_id": user_id, "error": str(e)}
    finally:
        auto_monitors.finished(org_id, hold)
        _auto_monitors_ended(user_id, session_id, reply, finished_ok, again, bool(asker))


def _auto_monitors_refused(user_id: str, org_id: Optional[str], asker: str, asked: bool) -> Optional[str]:
    """Why a queued run does not begin, as its status, or None. It waited in a queue, and things change meanwhile."""
    from services.actions import auto_monitors

    if not auto_monitors.enabled():
        return "off"
    # The admin it runs as may have left or lost the role since.
    if auto_monitors.owner(org_id) != user_id:
        return "no_owner"
    if not asker:
        return None
    # And the person whose doing it is: the run reads what they may read, which nobody who left has a say
    # in, and one who asked for it must still be allowed to.
    return "asker_left" if auto_monitors.asker_lost(org_id, asker, asked) else None


def _auto_monitors_ended(user_id: str, session_id: Optional[str], reply: Optional[Dict[str, Any]],
                         finished_ok: bool, again: bool, for_a_person: bool = False) -> None:
    """What people hear once the run is over: whatever it made before it ended is there either way.
    *for_a_person*: the run read only what that person may read as well."""
    from services.actions import auto_monitors

    if not session_id:
        if reply:
            auto_monitors.after_run_not_started(reply, again)
        return
    if not finished_ok:
        _mark_auto_monitors_failed(session_id, user_id)
    auto_monitors.after_run(user_id, session_id, reply, finished_ok, for_a_person)


def _mark_auto_monitors_failed(session_id: str, user_id: str) -> None:
    """The Activity page must not list as completed a run that did not finish. Never raises.

    The chat itself ended and is marked completed by then, which _update_session_status leaves alone.
    """
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            if not set_rls_context(cur, conn, user_id, log_prefix="[AutoMonitors]"):
                return
            cur.execute("UPDATE chat_sessions SET status = 'failed', updated_at = NOW() "
                        "WHERE id = %s AND status IN ('in_progress', 'completed')", (session_id,))
            conn.commit()
    except Exception:
        logger.exception("[AutoMonitors] Could not mark the run's chat as failed")


def _auto_monitors_title(reply: Optional[Dict[str, Any]]) -> str:
    """What the Activity page lists the run as."""
    from services.actions import auto_monitors

    if not reply:
        return "Set up monitors (after discovery)"
    return "Set up monitors (asked by %s)" % (auto_monitors.person_name(reply.get("user_id") or "") or "a person")


DEFAULT_INTERVAL_HOURS = 24
MIN_INTERVAL_HOURS = 1


def _should_run_for_user(user_id: str) -> bool:
    """Check if enough time has passed since last prediscovery for this user."""
    from utils.auth.stateless_auth import get_user_preference
    from utils.db.connection_pool import db_pool
    from datetime import datetime, timedelta

    interval = get_user_preference(user_id, "prediscovery_interval_hours", DEFAULT_INTERVAL_HOURS)
    interval = max(MIN_INTERVAL_HOURS, int(interval or DEFAULT_INTERVAL_HOURS))

    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                from utils.auth.stateless_auth import set_rls_context
                if not set_rls_context(cur, conn, user_id, log_prefix="[Prediscovery]"):
                    return False
                cur.execute("""
                    SELECT created_at FROM chat_sessions
                    WHERE user_id = %s
                      AND ui_state->'triggerMetadata'->>'source' = 'prediscovery'
                    ORDER BY created_at DESC LIMIT 1
                """, (user_id,))
                row = cur.fetchone()
                if not row:
                    return True
                return datetime.now() - row[0] > timedelta(hours=interval)
    except Exception:
        return True


@celery_app.task(
    name="chat.background.prediscovery_task.run_prediscovery_all_orgs",
    bind=True,
    max_retries=0,
)
def run_prediscovery_all_orgs(self) -> Dict[str, Any]:
    """Run prediscovery for orgs that are due based on their configured interval."""
    logger.info("[Prediscovery] Starting scheduled check for all orgs")

    users = _get_users_with_integrations()
    if not users:
        logger.info("[Prediscovery] No users with integrations found")
        return {"status": "no_users", "processed": 0}

    seen_orgs = set()
    unique_users = []
    for u in users:
        if u["org_id"] not in seen_orgs:
            seen_orgs.add(u["org_id"])
            unique_users.append(u)

    dispatched = 0
    for u in unique_users:
        if _should_run_for_user(u["user_id"]):
            run_prediscovery.delay(user_id=u["user_id"], trigger="scheduled")
            dispatched += 1

    logger.info(f"[Prediscovery] Dispatched {dispatched}/{len(unique_users)} orgs (others not due yet)")
    return {"status": "dispatched", "orgs_due": dispatched, "orgs_total": len(unique_users)}
