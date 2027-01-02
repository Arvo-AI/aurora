from celery import Celery
from celery.schedules import crontab
import importlib
import os
import sys
import logging
from dotenv import load_dotenv

from routes.slack.slack_backfill_config import BACKFILL_INTERVAL_SECONDS

# ------------------------------------------------------------
# Configure root logger BEFORE Celery starts.
# Uses stdout-only logging for container-native log aggregation.
# Logs are accessible via `docker logs` or `kubectl logs`.
#
# IMPORTANT: sys.stdout must be passed explicitly to StreamHandler.
# The default (no argument) routes to sys.stderr, which causes GCP
# Cloud Logging to classify ALL log lines — including INFO — as ERROR
# severity, generating false-positive error-log-spike alerts (INC-445).
# ------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True  # Remove any existing handlers set by other modules to avoid duplicate logs
)

# Prevent Celery from replacing the root logger handlers when the worker
# starts. This MUST be set before the worker process initialises logging.
os.environ.setdefault("CELERYD_HIJACK_ROOT_LOGGER", "False")

# ------------------------------------------------------------

# Load environment variables
load_dotenv()

# Initialize Celery
redis_url = os.getenv('REDIS_URL', 'redis://redis:6379/0')
celery_app = Celery('aurora_tasks',
                    broker=redis_url,
                    backend=redis_url)

# ------------------------------------------------------------
# Tolerant result serializer.
#
# Background chat tasks run heavy async streaming; a cancelled coroutine can
# leave an ``asyncio.CancelledError`` embedded in the task's result/meta. The
# stock kombu JSON encoder then dies at RESULT-STORE time with
# ``EncodeError: Object of type CancelledError is not JSON serializable`` — a
# failure that happens AFTER the task body ran (in a pool callback), so it
# can't be caught by our task-level try/except and it poisons the result
# backend. Register a JSON serializer that stringifies any unknown object
# instead of raising, and use it for results so storing a result can never
# crash. Task *inputs* stay on strict 'json' (we control those payloads).
# ------------------------------------------------------------
try:
    import json as _json
    from kombu.serialization import register as _kombu_register

    def _tolerant_json_dumps(obj):
        # default=str: any non-JSON leaf (exceptions, objects) becomes its repr
        # rather than raising, so result encoding is always safe.
        return _json.dumps(obj, default=str)

    _kombu_register(
        "json-tolerant",
        _tolerant_json_dumps,
        _json.loads,
        content_type="application/x-json-tolerant",
        content_encoding="utf-8",
    )
    _RESULT_SERIALIZER = "json-tolerant"
except Exception as _ser_err:  # pragma: no cover - never block worker startup
    # Registration failed — fall back to the built-in 'json' serializer so the
    # config below never references an unregistered serializer (which would make
    # result storage fail at lookup time).
    _RESULT_SERIALIZER = "json"
    logging.getLogger(__name__).warning(
        "Could not register tolerant JSON serializer; falling back to 'json': %s", _ser_err
    )

# Configure SSL for Redis broker/backend when using rediss:// scheme
if redis_url.startswith('rediss://'):
    import ssl as _ssl
    _ssl_cert_reqs_map = {
        'none': _ssl.CERT_NONE,
        'optional': _ssl.CERT_OPTIONAL,
        'required': _ssl.CERT_REQUIRED,
    }
    _ssl_cert_reqs_str = os.getenv('REDIS_SSL_CERT_REQS', '').strip().lower()
    if not _ssl_cert_reqs_str:
        _ssl_cert_reqs_str = 'required'
    if _ssl_cert_reqs_str not in _ssl_cert_reqs_map:
        raise ValueError(f"Invalid REDIS_SSL_CERT_REQS={_ssl_cert_reqs_str!r}, must be one of: {', '.join(_ssl_cert_reqs_map)}")
    _broker_ssl = {
        'ssl_cert_reqs': _ssl_cert_reqs_map[_ssl_cert_reqs_str],
    }
    _ssl_ca_certs = os.getenv('REDIS_SSL_CA_CERTS')
    if _ssl_ca_certs:
        _broker_ssl['ssl_ca_certs'] = _ssl_ca_certs
    celery_app.conf.update(
        broker_use_ssl=_broker_ssl,
        redis_backend_use_ssl=_broker_ssl,
    )

# Configure Celery
celery_app.conf.update(
    task_serializer='json',
    accept_content=['json', 'json-tolerant'],
    result_serializer=_RESULT_SERIALIZER,
    result_accept_content=['json', 'json-tolerant'],
    timezone='UTC',
    enable_utc=True,
    task_track_started=True,
    task_time_limit=(60*60*3),  # 3 hour timeout
    worker_max_tasks_per_child=50,  # Restart worker periodically to reclaim memory
    worker_prefetch_multiplier=1,  # Process one task at a time
    broker_connection_retry_on_startup=True,  # Explicitly enable for Celery 6.0+
    result_expires=3600,  # Expire task results after 1 hour (backend= is set above)
    # ponytail: workers listen `-Q high,celery` (high first). Interactive
    # Bitbucket Incident Prevention must not sit behind a Save of N metadata jobs.
    task_routes={
        "tasks.slack_source_reply.deliver": {"queue": "detection"},
        "tasks.slack_source_reply.update": {"queue": "detection"},
        "tasks.slack_source_reply.started": {"queue": "detection"},
        "tasks.slack_source_reply.joined": {"queue": "detection"},
        # Someone waits to hear that something broke, and after 5 minutes every admin is told
        # instead: the opening summary and the sweep that sends (person_alerts.py) go ahead of
        # investigations that wait. So does the run that picks the person (team_routing.py).
        "chat.background.generate_incident_summary": {"queue": "high"},
        "tasks.slack_source_reply.retry_due": {"queue": "high"},
        "bitbucket.enable_change_gating_bulk": {"queue": "high"},
        # Same reason: a user clicking "Activate" on the Slack manage page must not
        # queue behind the description backfill, which can hold hundreds of
        # generate_channel_metadata jobs in the default queue (observed: an
        # activation sat at position 289/453, ~85 min behind).
        "routes.slack.slack_channel_metadata.bulk_activate_channels_task": {"queue": "high"},
        # Someone just clicked "See a demo incident" and is watching the thread.
        "routes.slack.slack_onboarding.run_demo_incident_task": {"queue": "high"},
        "routes.slack.slack_onboarding.publish_home_task": {"queue": "high"},
        "routes.slack.slack_onboarding.send_welcome_dm_task": {"queue": "high"},
        "routes.teams.teams_channel_metadata.bulk_activate_channels_task": {"queue": "high"},
        # An investigation has ended and its incident shows "summarizing" until
        # this has run: behind a backlog in the default queue the sweep takes the
        # report for lost and calls it failed before it is written.
        "chat.background.generate_incident_summary_from_chat": {"queue": "high"},
        # Check runs get their own queue, listed last on the workers. A backlog of
        # checks must never sit in front of an investigation in the default queue.
        "services.detection.runner.run_check": {"queue": "detection"},
        "services.detection.runner.run_fire_drill": {"queue": "detection"},
        # Reading chat calls Slack and a model; it must not sit in front of an RCA either.
        "services.detection.chat_intake.read_chat_for_org": {"queue": "detection"},
        # A model call that only words the Monitoring page: never ahead of an RCA.
        "services.detection.runner.describe_checks": {"queue": "detection"},
        # A monitor's heartbeat runs its checks with no model: the same queue as the checks above.
        "services.actions.monitor_heartbeat.beat": {"queue": "detection"},
    },
    # Explicitly include task modules from their new locations
    include=[
        'connectors.gcp_connector.gcp_post_auth_tasks',
        'routes.gcp.root_project_tasks',
        'routes.grafana.tasks',
        'routes.datadog.tasks',
        'routes.netdata.tasks',
        'routes.splunk.tasks',
        'routes.elastic.tasks',
        'routes.dynatrace.tasks',
        'routes.bigpanda.tasks',
        'routes.pagerduty.tasks',
        'routes.opsgenie.tasks',
        'routes.newrelic.tasks',
        'routes.sentry.tasks',
        'routes.jenkins.tasks',
        'routes.jira.tasks',
        'routes.spinnaker.tasks',
        'routes.incidentio.tasks',
        'routes.servicenow.tasks',
        'routes.gcpmonitoring.tasks',
        'routes.ocimonitoring.tasks',
        'routes.vercel.tasks',
        'routes.railway.tasks',
        'routes.rootly.tasks',
        'routes.slack.slack_onboarding',
        'utils.terminal.terminal_pod_cleanup',
        'utils.secrets.pending_deletions',
        'chat.background.task',
        'chat.background.rca_dispatch',
        'chat.background.summarization',
        'chat.background.visualization_generator',
        'chat.background.prediscovery_task',
        'services.memory.migration_task',
        'services.memory.collector',
        'services.discovery.tasks',
        'utils.aws.credential_refresh',
        'routes.aws.cloudwatch_tasks',
        'tasks.slack_source_reply',
        'tasks.github_webhook_tasks',
        'tasks.bitbucket_webhook_tasks',
        'tasks.change_gating',
        'routes.bitbucket.bitbucket_selection',
        'routes.github.github_repo_metadata',
        'routes.slack.slack_channel_metadata',
        'routes.teams.teams_channel_metadata',
        'utils.repo_metadata',
        'services.actions.scheduler',
        'services.actions.monitor_heartbeat',
        'services.detection.runner',
        'services.detection.chat_intake',
        'services.connectors.heal',
    ],
    # Periodic task schedule
    beat_schedule={
        'retry-due-slack-source-replies': {'task': 'tasks.slack_source_reply.retry_due', 'schedule': 60.0},
        'retry-pending-secret-deletions': {'task': 'utils.secrets.pending_deletions.retry', 'schedule': 3600.0},
        'cleanup-idle-terminal-pods': {
            'task': 'utils.terminal.terminal_pod_cleanup.cleanup_terminal_pods_task',
            'schedule': 600.0,  # Every 10 minutes
        },
        'cleanup-stale-background-chats': {
            'task': 'chat.background.cleanup_stale_sessions',
            'schedule': 300.0,  # Every 5 minutes
        },
        # Starts alert RCAs that were queued over the org's budget.
        'drain-queued-rcas': {
            'task': 'chat.background.drain_queued_rcas',
            'schedule': 60.0,
        },
        'run-full-discovery': {
            'task': 'services.discovery.tasks.run_full_discovery',
            'schedule': float(os.getenv('DISCOVERY_INTERVAL_HOURS', '1')) * 3600,  # Default: every hour
        },
        'mark-stale-services': {
            'task': 'services.discovery.tasks.mark_stale_services',
            'schedule': 86400.0,  # Daily (24 hours)
        },
        'run-prediscovery': {
            'task': 'chat.background.prediscovery_task.run_prediscovery_all_orgs',
            'schedule': 3600.0,  # Check hourly; per-org interval controlled by prediscovery_interval_hours preference
        },
        'refresh-aws-credentials': {
            'task': 'utils.aws.credential_refresh.refresh_aws_credentials',
            'schedule': 600.0,  # Every 10 minutes
        },
        'run-scheduled-actions': {
            'task': 'services.actions.scheduler.run_scheduled_actions',
            'schedule': 60.0,  # Check every minute
        },
        # A monitor's checks (DEV-1880): due every 15 minutes each, looked for every minute.
        'run-due-monitor-heartbeats': {
            'task': 'services.actions.monitor_heartbeat.heartbeat_due',
            'schedule': 60.0,
        },
        # Detection checks: saved read-only commands, run with no model.
        'run-due-detection-checks': {
            'task': 'services.detection.runner.run_due_checks',
            'schedule': 60.0,  # Check every minute; each check has its own interval
        },
        # Standing questions are answered by an investigation each time. Checked every
        # five minutes; each question has its own interval, a day by default.
        'run-due-detection-questions': {
            'task': 'services.detection.runner.run_due_questions',
            'schedule': 300.0,
        },
        'grade-detection-fires': {
            'task': 'services.detection.runner.grade_fires',
            'schedule': 600.0,
        },
        'watch-detection-access': {
            'task': 'services.detection.runner.watch_access',
            'schedule': 900.0,
        },
        'spend-detection-attention': {
            'task': 'services.detection.runner.spend_attention',
            'schedule': 900.0,
        },
        'run-detection-fire-drills': {
            'task': 'services.detection.runner.run_fire_drills',
            'schedule': crontab(day_of_week=0, hour=6, minute=10),
        },
        # Queues one task per org. An org whose channels are all off reads nothing.
        'read-detection-chat': {
            'task': 'services.detection.chat_intake.read_chat',
            'schedule': 60.0,
        },
        # Fixed times of day, not intervals: beat counts an interval from when it
        # started, so a deploy more often than the interval would mean never.
        'consolidate-detection-checks': {
            'task': 'services.detection.runner.consolidate_checks',
            'schedule': crontab(hour=4, minute=10),
        },
        'review-detection-checks': {
            'task': 'services.detection.runner.review_checks',
            'schedule': crontab(hour=5, minute=10),
        },
        'tidy-detection-chat-reports': {
            'task': 'services.detection.chat_intake.tidy_chat_reports',
            'schedule': crontab(hour=4, minute=40),
        },
        # Safety net for connector rows whose owner was removed outside the
        # member-deletion path. Not on the minute action tick.
        'reassign-orphaned-connectors': {
            'task': 'services.connectors.heal.reassign_orphaned_connectors',
            'schedule': 3600.0,
        },
        # Safety net so every Slack channel Aurora is a member of eventually gets
        # an LLM description (agent routing only offers described channels).
        # Reconcile passes are user-triggered and capped per pass, so without this
        # the tail of a large membership stays invisible to routing.
        'backfill-slack-channel-descriptions': {
            'task': 'routes.slack.slack_channel_metadata.backfill_channel_descriptions',
            'schedule': BACKFILL_INTERVAL_SECONDS,  # Every 15 minutes
        },
        # Safety net so GitHub repos missed by an import or a webhook still
        # get PR reviews (new repos, imports that hit a GitHub outage).
        'sync-github-installation-repos': {
            'task': 'routes.github.github_repo_metadata.sync_installation_repos',
            'schedule': 3600.0,
        },
        'backfill-teams-channel-descriptions': {
            'task': 'routes.teams.teams_channel_metadata.backfill_channel_descriptions',
            'schedule': BACKFILL_INTERVAL_SECONDS,
        },
    },
    beat_schedule_filename='celerybeat-schedule',
    worker_hijack_root_logger=False
) 

# Manually import task modules to ensure they're registered
# This is crucial after moving the files to new locations
try:
    import connectors.gcp_connector.gcp_post_auth_tasks
    import routes.gcp.root_project_tasks
    logging.info("GCP task modules imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import GCP task modules: {e}")

try:
    import chat.background.task
    import chat.background.summarization
    import chat.background.visualization_generator
    logging.info("Background chat tasks imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import background chat tasks: {e}")

try:
    import routes.dynatrace.tasks  # noqa: F401
    logging.info("Dynatrace tasks imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import Dynatrace tasks: {e}")

try:
    import routes.bigpanda.tasks  # noqa: F401
    logging.info("BigPanda tasks imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import BigPanda tasks: {e}")

try:
    import routes.pagerduty.tasks
    logging.info("PagerDuty tasks imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import PagerDuty tasks: {e}")

try:
    import routes.servicenow.tasks  # noqa: F401
    logging.info("ServiceNow tasks imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import ServiceNow tasks: {e}")

try:
    import routes.opsgenie.tasks  # noqa: F401
    logging.info("OpsGenie tasks imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import OpsGenie tasks: {e}")

try:
    import routes.jenkins.tasks  # noqa: F401
    logging.info("Jenkins tasks imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import Jenkins tasks: {e}")

try:
    import routes.spinnaker.tasks  # noqa: F401
    logging.info("Spinnaker tasks imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import Spinnaker tasks: {e}")

try:
    import services.discovery.tasks
    logging.info("Discovery tasks imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import discovery tasks: {e}")

try:
    import chat.background.prediscovery_task  # noqa: F401
    logging.info("Prediscovery task imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import prediscovery task: {e}")

try:
    import utils.aws.credential_refresh
    logging.info("AWS credential refresh task imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import AWS credential refresh task: {e}")

try:
    import routes.newrelic.tasks  # noqa: F401
    logging.info("New Relic tasks imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import New Relic tasks: {e}")

try:
    importlib.import_module("tasks.github_webhook_tasks")
    logging.info("GitHub webhook dispatcher task imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import GitHub webhook dispatcher task: {e}")

try:
    import routes.sentry.tasks  # noqa: F401
    logging.info("Sentry tasks imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import Sentry tasks: {e}")

try:
    import routes.github.github_repo_metadata  # noqa: F401
    logging.info("GitHub repo metadata task imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import GitHub repo metadata task: {e}")

try:
    importlib.import_module("routes.slack.slack_channel_metadata")  # registers Celery task
    logging.info("Slack channel metadata task imported successfully")
except ImportError as e:
    logging.warning(f"Failed to import Slack channel metadata task: {e}")

# Log the number of registered tasks for debugging
if hasattr(celery_app, 'tasks'):
    non_celery_tasks = [t for t in celery_app.tasks.keys() if not t.startswith('celery.')]
    logging.info("Registered %d custom tasks: %s", len(non_celery_tasks), non_celery_tasks)


# ---------------------------------------------------------------------------
# Worker pre-warming: heavy singletons are initialized once per child process
# so the first task doesn't pay a cold-start penalty.
# ---------------------------------------------------------------------------
import threading

try:
    from celery.signals import worker_init, worker_process_init
except (ImportError, ModuleNotFoundError):
    # Tests stub celery as MagicMock when the package isn't installed (see
    # tests/conftest.py), so celery.signals isn't importable outside workers.
    worker_init = worker_process_init = None

_prewarm_ready = threading.Event()

_prewarm_logger = logging.getLogger("celery.prewarm")


if worker_init is not None:

    @worker_init.connect
    def _deny_proc_access(**kwargs):
        """Runs in the worker master before the pool forks, so every child inherits it.

        Task code runs agent shell commands as same-uid children; without this
        they could read the master's secrets from /proc/<pid>/environ.
        """
        from utils.security.subprocess_env import deny_same_uid_proc_access
        deny_same_uid_proc_access()


    @worker_init.connect
    def _mark_background_worker(**kwargs):
        """Lets this process, and the pool it forks, finish work for a user removed meanwhile."""
        from utils.auth import stateless_auth
        stateless_auth._background_worker = True


if worker_process_init is not None:

    @worker_process_init.connect
    def _prewarm_worker(**kwargs):
        """Kick off singleton init in a background thread.

        worker_process_init has a ~4s timeout before the parent kills the child,
        so we can't block here. Task code calls _prewarm_ready.wait() instead.
        """

        def _do_prewarm():
            try:
                from guardrails.input_rail import _ensure_rails_in_thread
                _ensure_rails_in_thread()
                _prewarm_logger.info("[PREWARM] NeMo Guardrails ready")
            except Exception as e:
                _prewarm_logger.warning("[PREWARM] Guardrails init failed: %s", e)

            try:
                from chat.backend.agent.tools.mcp_preloader import start_mcp_preloader
                start_mcp_preloader()
                _prewarm_logger.info("[PREWARM] MCP Preloader started")
            except Exception as e:
                _prewarm_logger.warning("[PREWARM] MCP Preloader failed: %s", e)

            try:
                from chat.background.task import _get_worker_agent
                _get_worker_agent()
                _prewarm_logger.info("[PREWARM] Agent singleton ready")
            except Exception as e:
                _prewarm_logger.warning("[PREWARM] Agent singleton failed: %s", e)

            _prewarm_ready.set()

        threading.Thread(target=_do_prewarm, name="celery-prewarm", daemon=True).start()
else:
    # No worker signal hook (e.g. pytest stubs celery) — don't block task code.
    _prewarm_ready.set()
