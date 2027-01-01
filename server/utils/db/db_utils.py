import psycopg2
import psycopg2.extras
import logging
from psycopg2 import DatabaseError
from dotenv import load_dotenv
import os
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize

# Load environment variables
load_dotenv()

# Configure logging
logging.basicConfig(
    level=logging.DEBUG,  # Detailed logs
    format="%(asctime)s - %(levelname)s - %(message)s",
)


# Unified database configuration using POSTGRES_* env vars
# All values must be set via environment (see .env.example)
DB_PARAMS = {
    "dbname": os.environ["POSTGRES_DB"],
    "user": os.environ["POSTGRES_USER"],
    "password": os.getenv("POSTGRES_PASSWORD", ""),
    "host": os.environ["POSTGRES_HOST"],
    "port": int(os.environ["POSTGRES_PORT"]),
}
_pg_sslmode = os.getenv("POSTGRES_SSLMODE", "prefer")
if _pg_sslmode:
    DB_PARAMS["sslmode"] = _pg_sslmode
    _pg_sslrootcert = os.getenv("POSTGRES_SSLROOTCERT")
    if _pg_sslrootcert:
        DB_PARAMS["sslrootcert"] = _pg_sslrootcert


def ensure_database_exists():
    """Ensure that the target database exists.
    On local Docker, connects to 'postgres' DB to check/create the target DB.
    On managed databases (e.g. RDS) where the user may lack access to 'postgres',
    falls back to verifying the target DB is reachable directly."""
    logging.debug("Starting the database existence check.")
    conn = None
    cursor = None
    try:
        # Try connecting to 'postgres' database to check/create target database
        init_params = DB_PARAMS.copy()
        init_params["dbname"] = "postgres"

        logging.debug(f"Connecting to postgres database as {init_params['user']}")
        conn = psycopg2.connect(**init_params)
        conn.autocommit = True
        cursor = conn.cursor()  # No RLS needed — infrastructure DDL/bootstrap
        logging.info("Connected to postgres database.")

        # Create the target database if it doesn't exist
        target_db = DB_PARAMS["dbname"]
        cursor.execute(f"SELECT 1 FROM pg_database WHERE datname = '{target_db}';")
        if not cursor.fetchone():
            cursor.execute(f"CREATE DATABASE {target_db};")
            logging.info(f"Database '{target_db}' created successfully.")
        else:
            logging.info(f"Database '{target_db}' already exists.")

    except psycopg2.OperationalError:
        logging.info(
            "Cannot connect to 'postgres' database (likely managed DB). "
            "Verifying target database '%s' is reachable directly.",
            DB_PARAMS["dbname"],
        )
        if cursor:
            cursor.close()
            cursor = None
        if conn:
            conn.close()
            conn = None
        try:
            conn = psycopg2.connect(**DB_PARAMS)
            logging.info(f"Database '{DB_PARAMS['dbname']}' is reachable.")
        except Exception as e:
            logging.error(f"Cannot connect to target database: {e}")
            raise
    except Exception as e:
        logging.error(f"Error ensuring database exists: {e}")
        raise
    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()
        logging.debug("Connection closed.")


def connect_to_db_as_admin():
    """
    DEPRECATED: Use db_pool.get_admin_connection() context manager instead.
    Connect to the target database using admin credentials.
    """
    from utils.db.db_adapters import connect_to_db_as_admin as adapter_connect_admin

    return adapter_connect_admin()


def connect_to_db_as_user():
    """
    DEPRECATED: Use db_pool.get_user_connection() context manager instead.
    Connect to the target database using appuser credentials.
    """
    from utils.db.db_adapters import connect_to_db_as_user as adapter_connect_user

    return adapter_connect_user()


def initialize_tables():
    """Create tables and apply RLS policies using the admin connection,
    then transfer ownership to appuser."""
    logging.debug("Initializing Kubernetes database tables using admin credentials.")
    try:
        with db_pool.get_admin_connection() as conn:
            cursor = conn.cursor()  # No RLS needed — schema migration/DDL

            # Acquire transaction-level advisory lock — blocks until the holder
            # finishes and auto-releases on commit or rollback, so it can't leak
            # back into the connection pool.
            cursor.execute("SELECT pg_advisory_xact_lock(1234567890);")

            # Set a lock_timeout for all DDL in this function so that startup
            # doesn't hang indefinitely if a stale transaction holds a conflicting
            # lock on a table we need to ALTER.
            cursor.execute("SET lock_timeout = '5s';")

            # Define table creation scripts.
            create_tables = {
                "k8s_pods": """
                    CREATE TABLE IF NOT EXISTS k8s_pods (
                        id SERIAL PRIMARY KEY,
                        namespace VARCHAR(255) NOT NULL,
                        pod_name VARCHAR(255) NOT NULL,
                        status VARCHAR(50) NOT NULL,
                        project_id VARCHAR(255) NOT NULL,
                        cluster_name VARCHAR(255) NOT NULL,
                        user_id VARCHAR(1000),
                        org_id VARCHAR(255),
                        provider VARCHAR(50),
                        UNIQUE (pod_name, namespace, project_id, cluster_name, user_id)
                    );
                """,
                "k8s_nodes": """
                    CREATE TABLE IF NOT EXISTS k8s_nodes (
                        id SERIAL PRIMARY KEY,
                        node_name VARCHAR(255) NOT NULL,
                        status VARCHAR(50),
                        project_id VARCHAR(255) NOT NULL,
                        cluster_name VARCHAR(255) NOT NULL,
                        user_id VARCHAR(1000),
                        org_id VARCHAR(255),
                        provider VARCHAR(50),
                        UNIQUE (node_name, project_id, cluster_name, user_id)
                    );
                """,
                "k8s_node_conditions": """
                    CREATE TABLE IF NOT EXISTS k8s_node_conditions (
                        id SERIAL PRIMARY KEY,
                        node_name VARCHAR(255) NOT NULL,
                        project_id VARCHAR(255) NOT NULL,
                        cluster_name VARCHAR(255) NOT NULL,
                        last_heartbeat_time TIMESTAMP,
                        last_transition_time TIMESTAMP,
                        message TEXT,
                        reason TEXT,
                        status TEXT,
                        type TEXT,
                        user_id VARCHAR(1000),
                        org_id VARCHAR(255),
                        provider VARCHAR(50),
                        FOREIGN KEY (node_name, project_id, cluster_name, user_id) REFERENCES k8s_nodes (node_name, project_id, cluster_name, user_id) ON DELETE CASCADE,
                        UNIQUE (node_name, project_id, cluster_name, type, user_id)
                    );
                """,
                "k8s_services": """
                    CREATE TABLE IF NOT EXISTS k8s_services (
                        id SERIAL PRIMARY KEY,
                        namespace VARCHAR(255) NOT NULL,
                        service_name VARCHAR(255) NOT NULL,
                        type VARCHAR(50) NOT NULL,
                        project_id VARCHAR(255) NOT NULL,
                        cluster_name VARCHAR(255) NOT NULL,
                        user_id VARCHAR(1000),
                        org_id VARCHAR(255),
                        provider VARCHAR(50),
                        UNIQUE (service_name, namespace, project_id, cluster_name, user_id)

                    );
                """,
                "k8s_deployments": """
                    CREATE TABLE IF NOT EXISTS k8s_deployments (
                        id SERIAL PRIMARY KEY,
                        namespace VARCHAR(255) NOT NULL,
                        deployment_name VARCHAR(255) NOT NULL,
                        replicas INT,
                        project_id VARCHAR(255) NOT NULL,
                        cluster_name VARCHAR(255) NOT NULL,
                        user_id VARCHAR(1000),
                        org_id VARCHAR(255),
                        provider VARCHAR(50),
                        UNIQUE (deployment_name, namespace, project_id, cluster_name, user_id)
                    );
                """,
                "k8s_ingresses": """
                    CREATE TABLE IF NOT EXISTS k8s_ingresses (
                        id SERIAL PRIMARY KEY,
                        namespace VARCHAR(255) NOT NULL,
                        ingress_name VARCHAR(255) NOT NULL,
                        project_id VARCHAR(255) NOT NULL,
                        cluster_name VARCHAR(255) NOT NULL,
                        user_id VARCHAR(1000),
                        org_id VARCHAR(255),
                        provider VARCHAR(50),
                        UNIQUE (ingress_name, namespace, project_id, cluster_name, user_id)
                    );
                """,
                "k8s_pod_metrics": """
                    CREATE TABLE IF NOT EXISTS k8s_pod_metrics (
                        id SERIAL PRIMARY KEY,
                        pod_name VARCHAR(255) NOT NULL,
                        namespace VARCHAR(255) NOT NULL,
                        cpu_usage TEXT,
                        memory_usage TEXT,
                        project_id VARCHAR(255) NOT NULL,
                        cluster_name VARCHAR(255) NOT NULL,
                        user_id VARCHAR(1000),
                        org_id VARCHAR(255),
                        provider VARCHAR(50),
                        UNIQUE (pod_name, namespace, project_id, cluster_name, user_id)
                    );
                """,
                "k8s_node_metrics": """
                    CREATE TABLE IF NOT EXISTS k8s_node_metrics (
                        id SERIAL PRIMARY KEY,
                        node_name VARCHAR(255) NOT NULL,
                        cpu_usage TEXT,
                        memory_usage TEXT,
                        project_id VARCHAR(255) NOT NULL,
                        cluster_name VARCHAR(255) NOT NULL,
                        user_id VARCHAR(1000),
                        org_id VARCHAR(255),
                        provider VARCHAR(50),
                        UNIQUE (node_name, project_id, cluster_name, user_id)
                    );
                """,
                "cloud_billing_usage": """
                    CREATE TABLE IF NOT EXISTS cloud_billing_usage (
                        id SERIAL PRIMARY KEY,
                        service VARCHAR(255) NOT NULL,
                        sku VARCHAR(255),
                        category VARCHAR(255),
                        cost NUMERIC NOT NULL,
                        usage NUMERIC,
                        unit VARCHAR(50),
                        usage_date DATE NOT NULL,
                        region VARCHAR(255),
                        project_id VARCHAR(255) NOT NULL,
                        currency VARCHAR(10),
                        dataset_id VARCHAR(255),
                        table_name VARCHAR(255),
                        user_id VARCHAR(1000),
                        org_id VARCHAR(255),
                        provider VARCHAR(50),
                        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE (service, sku, category, usage_date, region, project_id, dataset_id, user_id)
                    );
                """,
                "provider_metrics": """
                    CREATE TABLE IF NOT EXISTS provider_metrics (
                        id SERIAL PRIMARY KEY,
                        metric_name VARCHAR(255) NOT NULL,
                        value FLOAT NOT NULL,
                        timestamp TIMESTAMP NOT NULL,
                        labels JSONB,
                        resource_type VARCHAR(255),
                        resource_labels JSONB,
                        category VARCHAR(50),
                        unit VARCHAR(50),
                        user_id VARCHAR(50),
                        org_id VARCHAR(255),
                        provider VARCHAR(50),
                        UNIQUE (metric_name, timestamp, labels, resource_type, resource_labels, category, unit, user_id)
                    );
                """,
                "user_tokens": """
                    CREATE TABLE IF NOT EXISTS user_tokens (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        token_data JSONB,
                        secret_ref VARCHAR(512),
                        provider VARCHAR(50) NOT NULL,
                        tenant_id VARCHAR(255),
                        client_id VARCHAR(255),
                        client_secret VARCHAR(255),
                        subscription_name VARCHAR(255),
                        subscription_id VARCHAR(255),
                        email VARCHAR(255),
                        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        session_data JSONB,
                        last_activity TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        is_active BOOLEAN DEFAULT true,
                        UNIQUE NULLS NOT DISTINCT (org_id, provider)
                    );
                """,
                "connected_repos": """
                    CREATE TABLE IF NOT EXISTS connected_repos (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        provider VARCHAR(20) NOT NULL DEFAULT 'github',
                        repo_full_name VARCHAR(512) NOT NULL,
                        repo_id INTEGER,
                        default_branch VARCHAR(255),
                        is_private BOOLEAN DEFAULT false,
                        metadata_summary TEXT,
                        metadata_status VARCHAR(20) DEFAULT 'pending',
                        repo_data JSONB,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(user_id, provider, repo_full_name)
                    );
                """,
                # Slack channels Aurora can see. Mirrors connected_repos: each
                # channel carries an LLM-generated (and user/agent-editable)
                # description in metadata_summary so the agent can decide which
                # channel(s) are relevant for a given incident/notification.
                # channel_type is a best-effort classification
                # ('incident'/'team'/'general') from the description task.
                "slack_channels": """
                    CREATE TABLE IF NOT EXISTS slack_channels (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        provider VARCHAR(20) NOT NULL DEFAULT 'slack',
                        team_id VARCHAR(64),
                        channel_id VARCHAR(64) NOT NULL,
                        channel_name VARCHAR(512),
                        is_private BOOLEAN DEFAULT false,
                        is_member BOOLEAN DEFAULT false,
                        is_archived BOOLEAN DEFAULT false,
                        channel_type VARCHAR(20) DEFAULT 'unknown',
                        detected_platform VARCHAR(40),
                        metadata_summary TEXT,
                        metadata_status VARCHAR(20) DEFAULT 'pending',
                        channel_data JSONB,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        name_seen_at TIMESTAMP,
                        UNIQUE(user_id, provider, channel_id)
                    );

                    -- When the provider reported channel_name (taken before the fetch,
                    -- see registry.observed_now). updated_at is
                    -- also moved by the description task, so it cannot tell which of
                    -- a channel's rows (one per user) has its current name.
                    ALTER TABLE slack_channels ADD COLUMN IF NOT EXISTS name_seen_at TIMESTAMP;
                """,
                "github_installations": """
                    CREATE TABLE IF NOT EXISTS github_installations (
                        id SERIAL PRIMARY KEY,
                        installation_id BIGINT NOT NULL UNIQUE,
                        account_login VARCHAR(255) NOT NULL,
                        account_id BIGINT NOT NULL,
                        account_type VARCHAR(20) NOT NULL CHECK (account_type IN ('User', 'Organization')),
                        target_type VARCHAR(20) NOT NULL,
                        permissions JSONB NOT NULL DEFAULT '{}'::jsonb,
                        events JSONB NOT NULL DEFAULT '[]'::jsonb,
                        repository_selection VARCHAR(20) NOT NULL DEFAULT 'selected',
                        suspended_at TIMESTAMP NULL,
                        permissions_pending_update BOOLEAN NOT NULL DEFAULT FALSE,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """,
                "user_github_installations": """
                    CREATE TABLE IF NOT EXISTS user_github_installations (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255) NULL,
                        installation_id BIGINT NOT NULL REFERENCES github_installations(installation_id) ON DELETE CASCADE,
                        linked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        disconnected_at TIMESTAMP NULL,
                        is_primary BOOLEAN NOT NULL DEFAULT FALSE,
                        UNIQUE(user_id, installation_id)
                    );
                """,
                # Repos an org removed in the repo picker. Automatic imports
                # skip them; picking one again, or granting it again on
                # GitHub, clears the row.
                "github_repo_exclusions": """
                    CREATE TABLE IF NOT EXISTS github_repo_exclusions (
                        org_id VARCHAR(255) NOT NULL,
                        repo_full_name VARCHAR(512) NOT NULL,
                        excluded_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (org_id, repo_full_name)
                    );
                """,
                # One row per alert investigation model routing looked at: the plan,
                # what happened, whether the strong model confirmed the cheap model's
                # draft, and what the run cost against the strong model alone.
                "rca_routing_runs": """
                    CREATE TABLE IF NOT EXISTS rca_routing_runs (
                        id BIGSERIAL PRIMARY KEY,
                        org_id VARCHAR(255) NOT NULL,
                        user_id VARCHAR(1000),
                        session_id VARCHAR(50),
                        incident_id UUID,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        incident_class TEXT NOT NULL DEFAULT '',
                        source VARCHAR(50),
                        severity VARCHAR(20),
                        plan_mode VARCHAR(30) NOT NULL,
                        audit BOOLEAN NOT NULL DEFAULT FALSE,
                        cheap_model VARCHAR(255),
                        strong_model VARCHAR(255) NOT NULL,
                        baseline_model VARCHAR(255),
                        plan_reason TEXT,
                        handoff_reason VARCHAR(40),
                        gather_steps INTEGER NOT NULL DEFAULT 0,
                        conclude_steps INTEGER NOT NULL DEFAULT 0,
                        strong_tool_calls INTEGER NOT NULL DEFAULT 0,
                        concluded_by VARCHAR(10),
                        verdict VARCHAR(12),
                        verdict_note TEXT,
                        final_report TEXT,
                        actual_cost DECIMAL(12,6) NOT NULL DEFAULT 0,
                        baseline_cost DECIMAL(12,6) NOT NULL DEFAULT 0,
                        feedback VARCHAR(10),
                        feedback_by VARCHAR(1000),
                        feedback_at TIMESTAMPTZ
                    );

                    -- Columns added after the table first shipped.
                    ALTER TABLE rca_routing_runs ADD COLUMN IF NOT EXISTS baseline_model VARCHAR(255),
                        ADD COLUMN IF NOT EXISTS final_report TEXT;

                    CREATE INDEX IF NOT EXISTS idx_rca_routing_runs_org_created
                        ON rca_routing_runs(org_id, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_rca_routing_runs_incident
                        ON rca_routing_runs(incident_id);
                """,
                "webhook_deliveries": """
                    CREATE TABLE IF NOT EXISTS webhook_deliveries (
                        id SERIAL PRIMARY KEY,
                        delivery_id VARCHAR(64) NOT NULL UNIQUE,
                        event_type VARCHAR(64) NOT NULL,
                        installation_id BIGINT NULL,
                        received_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        processed_at TIMESTAMP NULL,
                        status VARCHAR(20) NOT NULL DEFAULT 'received',
                        error TEXT NULL,
                        repo_full_name VARCHAR(255) NULL,
                        gating_outcome VARCHAR(32) NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_received_at
                    ON webhook_deliveries(received_at);
                """,
                "user_manual_vms": """
                    CREATE TABLE IF NOT EXISTS user_manual_vms (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        name VARCHAR(255) NOT NULL,
                        ip_address VARCHAR(45) NOT NULL,
                        port INTEGER DEFAULT 22,
                        ssh_jump_command TEXT,
                        ssh_key_id INTEGER REFERENCES user_tokens(id) ON DELETE SET NULL,
                        ssh_username VARCHAR(255),
                        connection_verified BOOLEAN DEFAULT FALSE,
                        created_at TIMESTAMP DEFAULT NOW(),
                        updated_at TIMESTAMP DEFAULT NOW(),
                        UNIQUE(user_id, ip_address, port)
                    );
                """,
                "user_connections": """
                    CREATE TABLE IF NOT EXISTS user_connections (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        provider VARCHAR(50) NOT NULL,
                        account_id VARCHAR(255) NOT NULL,
                        role_arn VARCHAR(512),
                        read_only_role_arn VARCHAR(512),
                        connection_method VARCHAR(50),
                        region VARCHAR(50),
                        status VARCHAR(20) DEFAULT 'active',
                        last_verified_at TIMESTAMP,
                        UNIQUE(user_id, provider, account_id)
                    );
                """,
                "user_preferences": """
                    CREATE TABLE IF NOT EXISTS user_preferences (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        preference_key VARCHAR(255) NOT NULL,
                        preference_value JSONB,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(user_id, org_id, preference_key)
                    );
                """,
                "workspaces": """
                    CREATE TABLE IF NOT EXISTS workspaces (
                        id VARCHAR(50) PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        name VARCHAR(255) NOT NULL,
                        aws_external_id VARCHAR(36),                    -- UUID v4 for ExternalId (needed for STS)
                        aws_discovery_artifact_bucket VARCHAR(255),     -- S3 bucket for mirror.json
                        aws_discovery_artifact_key VARCHAR(255),        -- S3 key for mirror.json  
                        aws_discovery_summary JSONB,                    -- {principal_arn, managed_policy_names, counts}
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """,
                "aurora_deployments": """
                    CREATE TABLE IF NOT EXISTS aurora_deployments (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        deployment_name VARCHAR(255) NOT NULL,
                        project_id VARCHAR(255) NOT NULL,
                        deployment_id VARCHAR(255) UNIQUE NOT NULL,
                        region VARCHAR(100) DEFAULT 'us-central1',
                        status VARCHAR(50) DEFAULT 'creating',
                        service_accounts JSONB,
                        billing_account VARCHAR(255),
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        metadata JSONB,
                        UNIQUE(project_id, deployment_name),
                        UNIQUE(user_id, deployment_name)
                    );
                """,
                "deployment_tasks": """
                    CREATE TABLE IF NOT EXISTS deployment_tasks (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        task_id VARCHAR(255) NOT NULL,
                        deployment_id VARCHAR(255),
                        status VARCHAR(50),
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        task_data JSONB,
                        UNIQUE(user_id, task_id)
                    );
                """,
                "deployments": """
                    CREATE TABLE IF NOT EXISTS deployments (
                        id VARCHAR(50) PRIMARY KEY,
                        name VARCHAR(255) NOT NULL,
                        status VARCHAR(50) NOT NULL,
                        provider VARCHAR(50) NOT NULL,
                        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        project_id VARCHAR(255),
                        account_id VARCHAR(255),
                        cluster_name VARCHAR(255),
                        details JSONB,
                        url VARCHAR(255),
                        type VARCHAR(100),
                        error_msg VARCHAR(1000),
                        user_id VARCHAR(1000),
                        org_id VARCHAR(255),
                        task_id VARCHAR(100),
                        service_name_map JSONB
                    );
                """,
                "chat_sessions": """
                    CREATE TABLE IF NOT EXISTS chat_sessions (
                        id VARCHAR(50) PRIMARY KEY,
                        user_id VARCHAR(1000) NOT NULL,
                        org_id VARCHAR(255),
                        title VARCHAR(255) NOT NULL,
                        messages JSONB DEFAULT '[]'::jsonb,
                        ui_state JSONB DEFAULT '{}'::jsonb,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        is_active BOOLEAN DEFAULT true,
                        status VARCHAR(20) DEFAULT 'active',
                        incident_id UUID
                    );
                """,
                "llm_usage_tracking": """
                    CREATE TABLE IF NOT EXISTS llm_usage_tracking (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(1000) NOT NULL,
                        org_id VARCHAR(255),
                        session_id VARCHAR(50),
                        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        model_name VARCHAR(255) NOT NULL,
                        api_provider VARCHAR(100) DEFAULT 'openrouter',
                        request_type VARCHAR(100),
                        input_tokens INTEGER NOT NULL DEFAULT 0,
                        output_tokens INTEGER NOT NULL DEFAULT 0,
                        cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                        cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                        total_tokens INTEGER GENERATED ALWAYS AS (input_tokens + output_tokens) STORED,
                        estimated_cost DECIMAL(10,6) DEFAULT 0.00,
                        surcharge_rate DECIMAL(5,4) DEFAULT 0.0000,
                        surcharge_amount DECIMAL(10,6) GENERATED ALWAYS AS (estimated_cost * surcharge_rate) STORED,
                        total_cost_with_surcharge DECIMAL(10,6) GENERATED ALWAYS AS (estimated_cost * (1 + surcharge_rate)) STORED,
                        response_time_ms INTEGER,
                        error_message TEXT,
                        request_metadata JSONB DEFAULT '{}'::jsonb,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """,
                "cloud_feed_metadata": """
                    CREATE TABLE IF NOT EXISTS cloud_feed_metadata (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        project_id VARCHAR(255) NOT NULL,
                        provider VARCHAR(50) NOT NULL,
                        feed_name VARCHAR(255) NOT NULL,
                        feed_status VARCHAR(50) DEFAULT 'active',
                        topic_name VARCHAR(255) NOT NULL,
                        subscription_name VARCHAR(255) NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        last_notification_at TIMESTAMP,
                        notification_count INTEGER DEFAULT 0,
                        UNIQUE(user_id, project_id, provider)
                    );
                    
                    CREATE INDEX IF NOT EXISTS idx_feed_status ON cloud_feed_metadata(feed_status) WHERE feed_status = 'active';
                    CREATE INDEX IF NOT EXISTS idx_feed_user_project ON cloud_feed_metadata(user_id, project_id);
                """,
                "cloud_ingestion_state": """
                    CREATE TABLE IF NOT EXISTS cloud_ingestion_state (
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        provider VARCHAR(50) NOT NULL,
                        in_progress BOOLEAN DEFAULT FALSE,
                        total_projects INTEGER,
                        completed_projects INTEGER,
                        started_at TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (user_id, provider)
                    );
                    
                    CREATE INDEX IF NOT EXISTS idx_ingestion_in_progress ON cloud_ingestion_state(user_id, provider) WHERE in_progress = TRUE;
                """,
                "cloudwatch_alarms": """
                    CREATE TABLE IF NOT EXISTS cloudwatch_alarms (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        alarm_name TEXT,
                        alarm_arn TEXT,
                        state_value VARCHAR(50),
                        previous_state_value VARCHAR(50),
                        reason TEXT,
                        account_id VARCHAR(50),
                        region VARCHAR(100),
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        sns_message_id VARCHAR(255),
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    ALTER TABLE cloudwatch_alarms ADD COLUMN IF NOT EXISTS sns_message_id VARCHAR(255);

                    CREATE INDEX IF NOT EXISTS idx_cloudwatch_alarms_user_id ON cloudwatch_alarms(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_cloudwatch_alarms_state ON cloudwatch_alarms(state_value);
                    CREATE INDEX IF NOT EXISTS idx_cloudwatch_alarms_received_at ON cloudwatch_alarms(received_at DESC);
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_cloudwatch_alarms_sns_dedup ON cloudwatch_alarms(sns_message_id, user_id) WHERE sns_message_id IS NOT NULL;
                """,
                "grafana_alerts": """
                    CREATE TABLE IF NOT EXISTS grafana_alerts (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        alert_uid VARCHAR(255),
                        alert_title TEXT,
                        alert_state VARCHAR(50),
                        rule_name TEXT,
                        rule_url TEXT,
                        dashboard_url TEXT,
                        panel_url TEXT,
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    
                    CREATE INDEX IF NOT EXISTS idx_grafana_alerts_user_id ON grafana_alerts(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_grafana_alerts_state ON grafana_alerts(alert_state);
                    CREATE INDEX IF NOT EXISTS idx_grafana_alerts_received_at ON grafana_alerts(received_at DESC);
                """,
                "datadog_events": """
                    CREATE TABLE IF NOT EXISTS datadog_events (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        event_type VARCHAR(100),
                        event_title TEXT,
                        status VARCHAR(50),
                        scope TEXT,
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_datadog_events_user_id ON datadog_events(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_datadog_events_status ON datadog_events(status);
                    CREATE INDEX IF NOT EXISTS idx_datadog_events_received_at ON datadog_events(received_at DESC);
                """,
                "newrelic_events": """
                    CREATE TABLE IF NOT EXISTS newrelic_events (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        issue_id VARCHAR(255),
                        issue_title TEXT,
                        priority VARCHAR(20),
                        state VARCHAR(50),
                        entity_names TEXT,
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE UNIQUE INDEX IF NOT EXISTS idx_newrelic_events_org_issue
                        ON newrelic_events(org_id, issue_id) WHERE issue_id IS NOT NULL;
                    CREATE INDEX IF NOT EXISTS idx_newrelic_events_user_id ON newrelic_events(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_newrelic_events_state ON newrelic_events(state);
                    CREATE INDEX IF NOT EXISTS idx_newrelic_events_received_at ON newrelic_events(received_at DESC);
                """,
                "sentry_events": """
                    CREATE TABLE IF NOT EXISTS sentry_events (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        issue_id VARCHAR(255),
                        issue_title TEXT,
                        level VARCHAR(50),
                        project_slug VARCHAR(255),
                        resource VARCHAR(50),
                        action VARCHAR(50),
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    -- Old workers upsert one row per (issue_id, action). New workers
                    -- store each delivery separately, with its provider group in group_id.
                    ALTER TABLE sentry_events ADD COLUMN IF NOT EXISTS delivery_key TEXT,
                        ADD COLUMN IF NOT EXISTS group_id VARCHAR(255);
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_sentry_events_org_issue_action
                        ON sentry_events(org_id, issue_id, action) WHERE issue_id IS NOT NULL;
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_sentry_events_delivery
                        ON sentry_events(org_id, user_id, delivery_key);
                    CREATE INDEX IF NOT EXISTS idx_sentry_events_user_id ON sentry_events(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_sentry_events_resource ON sentry_events(resource);
                    CREATE INDEX IF NOT EXISTS idx_sentry_events_project ON sentry_events(project_slug);
                    CREATE INDEX IF NOT EXISTS idx_sentry_events_received_at ON sentry_events(received_at DESC);
                """,
                "netdata_alerts": """
                    CREATE TABLE IF NOT EXISTS netdata_verification_tokens (
                        user_id TEXT PRIMARY KEY,
                        token TEXT NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE TABLE IF NOT EXISTS netdata_alerts (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        alert_name TEXT,
                        alert_status VARCHAR(50),
                        alert_class VARCHAR(100),
                        alert_family VARCHAR(255),
                        chart VARCHAR(255),
                        host VARCHAR(255),
                        space VARCHAR(255),
                        room VARCHAR(255),
                        value TEXT,
                        message TEXT,
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        alert_hash VARCHAR(64) UNIQUE,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_netdata_alerts_user_id ON netdata_alerts(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_netdata_alerts_status ON netdata_alerts(alert_status);
                    CREATE INDEX IF NOT EXISTS idx_netdata_alerts_received_at ON netdata_alerts(received_at DESC);
                """,
                "pagerduty_events": """
                    CREATE TABLE IF NOT EXISTS pagerduty_events (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        event_type VARCHAR(100),
                        incident_id VARCHAR(255),
                        incident_title TEXT,
                        incident_status VARCHAR(50),
                        incident_urgency VARCHAR(20),
                        service_name VARCHAR(255),
                        service_id VARCHAR(255),
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_pagerduty_events_user_id ON pagerduty_events(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_pagerduty_events_incident_id ON pagerduty_events(incident_id);
                    CREATE INDEX IF NOT EXISTS idx_pagerduty_events_status ON pagerduty_events(incident_status);
                    CREATE INDEX IF NOT EXISTS idx_pagerduty_events_received_at ON pagerduty_events(received_at DESC);
                """,
                "servicenow_events": """
                    CREATE TABLE IF NOT EXISTS servicenow_events (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        event_type VARCHAR(50),
                        sys_id VARCHAR(64),
                        number VARCHAR(64),
                        incident_title TEXT,
                        incident_status VARCHAR(50),
                        severity VARCHAR(20),
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_servicenow_events_user_id ON servicenow_events(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_servicenow_events_sys_id ON servicenow_events(sys_id);
                    CREATE INDEX IF NOT EXISTS idx_servicenow_events_received_at ON servicenow_events(received_at DESC);
                """,
                "opsgenie_events": """
                    CREATE TABLE IF NOT EXISTS opsgenie_events (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        action VARCHAR(100),
                        alert_id VARCHAR(255),
                        alert_message TEXT,
                        priority VARCHAR(10),
                        status VARCHAR(50),
                        source VARCHAR(255),
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_opsgenie_events_user_id ON opsgenie_events(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_opsgenie_events_alert_id ON opsgenie_events(alert_id);
                    CREATE INDEX IF NOT EXISTS idx_opsgenie_events_received_at ON opsgenie_events(received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_opsgenie_events_status ON opsgenie_events(status);
                """,
                "incidents": """
                     CREATE TABLE IF NOT EXISTS incidents (
                         id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                         user_id VARCHAR(255) NOT NULL,
                         org_id VARCHAR(255),
                         source_type VARCHAR(20) NOT NULL,
                         source_alert_id INTEGER NOT NULL,
                         status VARCHAR(20) NOT NULL DEFAULT 'investigating',
                         severity VARCHAR(20),
                         alert_title TEXT,
                         alert_service TEXT,
                         alert_environment TEXT,
                         aurora_status VARCHAR(20) DEFAULT 'idle',
                         aurora_summary TEXT,
                         aurora_chat_session_id UUID,
                         rca_unfinished_reason VARCHAR(20),
                         rca_continuations INTEGER NOT NULL DEFAULT 0,
                         rca_run_task_id VARCHAR(255),
                         rca_celery_task_id VARCHAR(255),
                         rca_dispatched_at TIMESTAMP,
                         rca_queue_reason VARCHAR(20),
                         rca_queued_at TIMESTAMP,
                         rca_queued_request JSONB,
                         rca_start_attempts INTEGER NOT NULL DEFAULT 0,
                         started_at TIMESTAMP NOT NULL,
                         analyzed_at TIMESTAMP,
                         slack_message_ts VARCHAR(50),
                         google_chat_message_name VARCHAR(255),
                         pagerduty_note_id VARCHAR(64),
                         incidentio_update_id VARCHAR(64),
                         active_tab VARCHAR(10) DEFAULT 'thoughts',
                         created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                         updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                         merged_into_incident_id UUID REFERENCES incidents(id) ON DELETE SET NULL,
                         UNIQUE(org_id, source_type, source_alert_id, user_id)
                     );
                     
                     ALTER TABLE incidents ADD COLUMN IF NOT EXISTS slack_source_reply_ts VARCHAR(50);
                     ALTER TABLE incidents ADD COLUMN IF NOT EXISTS slack_source_reply_due TIMESTAMPTZ,
                         ADD COLUMN IF NOT EXISTS slack_source_target JSONB,
                         ADD COLUMN IF NOT EXISTS slack_source_reply_attempts INTEGER NOT NULL DEFAULT 0,
                         ADD COLUMN IF NOT EXISTS slack_source_reply_errors INTEGER NOT NULL DEFAULT 0;
                     CREATE INDEX IF NOT EXISTS idx_incidents_slack_source_due
                         ON incidents(org_id, slack_source_reply_due) WHERE slack_source_reply_due IS NOT NULL;
                     ALTER TABLE incidents ADD COLUMN IF NOT EXISTS slack_incident_channel VARCHAR(64),
                         ADD COLUMN IF NOT EXISTS slack_started_ts VARCHAR(50);
                     CREATE INDEX IF NOT EXISTS idx_incidents_slack_incident_channel
                         ON incidents(org_id, slack_incident_channel) WHERE slack_incident_channel IS NOT NULL;
                     -- The RCA posted again when a follow-up changes it: the report Slack has,
                     -- when the next one is due, and what was posted so far.
                     ALTER TABLE incidents ADD COLUMN IF NOT EXISTS slack_rca_posted_summary TEXT,
                         ADD COLUMN IF NOT EXISTS slack_rca_update_due TIMESTAMPTZ,
                         ADD COLUMN IF NOT EXISTS slack_rca_update JSONB;
                     CREATE INDEX IF NOT EXISTS idx_incidents_slack_rca_update_due
                         ON incidents(org_id, slack_rca_update_due) WHERE slack_rca_update_due IS NOT NULL;
                     -- Who was told right away, and when the next message is due (person_alerts.py).
                     ALTER TABLE incidents ADD COLUMN IF NOT EXISTS person_alert JSONB,
                         ADD COLUMN IF NOT EXISTS person_alert_due TIMESTAMPTZ;
                     CREATE INDEX IF NOT EXISTS idx_incidents_person_alert_due
                         ON incidents(org_id, person_alert_due) WHERE person_alert_due IS NOT NULL;
                     CREATE INDEX IF NOT EXISTS idx_incidents_user_id ON incidents(user_id, started_at DESC);
                     CREATE INDEX IF NOT EXISTS idx_incidents_status ON incidents(status);
                     CREATE INDEX IF NOT EXISTS idx_incidents_source ON incidents(source_type, source_alert_id);
                     CREATE INDEX IF NOT EXISTS idx_incidents_merged ON incidents(merged_into_incident_id) WHERE merged_into_incident_id IS NOT NULL;
                 """,
                "incident_alerts": """
                    CREATE TABLE IF NOT EXISTS incident_alerts (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        user_id VARCHAR(1000) NOT NULL,
                        org_id VARCHAR(255),
                        incident_id UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
                        source_type VARCHAR(20) NOT NULL,
                        source_alert_id INTEGER NOT NULL,
                        alert_title TEXT,
                        alert_service TEXT,
                        alert_severity VARCHAR(20),
                        correlation_strategy TEXT,
                        correlation_score FLOAT,
                        correlation_details JSONB,
                        alert_metadata JSONB,
                        received_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_incident_alerts_incident_id ON incident_alerts(incident_id);
                    CREATE INDEX IF NOT EXISTS idx_incident_alerts_source ON incident_alerts(source_type, source_alert_id);
                    CREATE INDEX IF NOT EXISTS idx_incident_alerts_incident_received ON incident_alerts(incident_id, received_at);
                """,
                "incident_suggestions": """
                    CREATE TABLE IF NOT EXISTS incident_suggestions (
                        id SERIAL PRIMARY KEY,
                        incident_id UUID REFERENCES incidents(id) ON DELETE CASCADE,
                        title TEXT NOT NULL,
                        description TEXT,
                        type VARCHAR(20),
                        risk VARCHAR(20),
                        command TEXT,
                        -- Fields for fix-type suggestions (code changes)
                        file_path TEXT,
                        original_content TEXT,
                        suggested_content TEXT,
                        user_edited_content TEXT,
                        repository TEXT,
                        pr_url TEXT,
                        pr_number INTEGER,
                        created_branch TEXT,
                        applied_at TIMESTAMP,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_incident_suggestions_incident_id ON incident_suggestions(incident_id);
                """,
                "incident_thoughts": """
                    CREATE TABLE IF NOT EXISTS incident_thoughts (
                        id SERIAL PRIMARY KEY,
                        incident_id UUID REFERENCES incidents(id) ON DELETE CASCADE,
                        timestamp TIMESTAMP NOT NULL,
                        content TEXT NOT NULL,
                        thought_type VARCHAR(20),
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    
                    CREATE INDEX IF NOT EXISTS idx_incident_thoughts_incident_id ON incident_thoughts(incident_id);
                """,
                "incident_citations": """
                    CREATE TABLE IF NOT EXISTS incident_citations (
                        id SERIAL PRIMARY KEY,
                        incident_id UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
                        citation_key VARCHAR(10) NOT NULL,
                        tool_name VARCHAR(255),
                        command TEXT,
                        output TEXT NOT NULL,
                        executed_at TIMESTAMP,
                        duration_ms INTEGER,
                        status VARCHAR(20) DEFAULT 'success',
                        error_message TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(incident_id, citation_key)
                    );

                    CREATE INDEX IF NOT EXISTS idx_incident_citations_incident_id ON incident_citations(incident_id);
                """,
                "execution_steps": """
                    CREATE TABLE IF NOT EXISTS execution_steps (
                        id SERIAL PRIMARY KEY,
                        -- NULL for tool calls made in a regular chat (no incident)
                        incident_id UUID REFERENCES incidents(id) ON DELETE CASCADE,
                        session_id VARCHAR(50) NOT NULL,
                        org_id VARCHAR(255),
                        step_index INTEGER NOT NULL,
                        tool_name VARCHAR(255) NOT NULL,
                        tool_call_id VARCHAR(255),
                        tool_input JSONB DEFAULT '{}'::jsonb,
                        tool_output TEXT,
                        status VARCHAR(20) NOT NULL DEFAULT 'running',
                        started_at TIMESTAMPTZ NOT NULL,
                        completed_at TIMESTAMPTZ,
                        duration_ms INTEGER,
                        error_message TEXT,
                        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_execution_steps_incident ON execution_steps(incident_id, step_index);
                    CREATE INDEX IF NOT EXISTS idx_execution_steps_session ON execution_steps(session_id);
                    CREATE INDEX IF NOT EXISTS idx_execution_steps_org_time ON execution_steps(org_id, started_at);
                """,
                "rca_notification_emails": """
                    CREATE TABLE IF NOT EXISTS rca_notification_emails (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(1000) NOT NULL,
                        org_id VARCHAR(255),
                        email VARCHAR(255) NOT NULL,
                        is_verified BOOLEAN DEFAULT FALSE,
                        is_enabled BOOLEAN DEFAULT TRUE,
                        verification_code VARCHAR(6),
                        verification_code_expires_at TIMESTAMP,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        verified_at TIMESTAMP,
                        UNIQUE(user_id, email),
                        UNIQUE(org_id, email)
                    );

                    CREATE INDEX IF NOT EXISTS idx_rca_emails_user_id ON rca_notification_emails(user_id);
                    CREATE INDEX IF NOT EXISTS idx_rca_emails_verified ON rca_notification_emails(user_id, is_verified);
                    CREATE INDEX IF NOT EXISTS idx_rca_emails_enabled ON rca_notification_emails(user_id, is_verified, is_enabled);
                """,
                # Phone numbers that get incident texts and may text Aurora back.
                # Not row-level-security protected, like users: an inbound text
                # arrives with nothing but a phone number, so the lookup runs
                # before any organization is known. Every other query filters
                # on org_id explicitly.
                # user_id is the member the number belongs to (a question texted
                # from it runs as them); added_by is who typed it in, the owner
                # or an admin. A number is confirmed for one person across the
                # install, the last to text its code from that phone; rows still
                # waiting for a code are not unique, so nobody can hold a number
                # they have not proved is theirs.
                "rca_notification_phones": """
                    CREATE TABLE IF NOT EXISTS rca_notification_phones (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(1000) NOT NULL,
                        org_id VARCHAR(255) NOT NULL,
                        phone VARCHAR(20) NOT NULL,
                        is_verified BOOLEAN DEFAULT FALSE,
                        is_enabled BOOLEAN DEFAULT TRUE,
                        verification_code VARCHAR(6),
                        verification_code_expires_at TIMESTAMP,
                        consented_at TIMESTAMP,
                        added_by VARCHAR(1000),
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        verified_at TIMESTAMP
                    );

                    -- A database that ran an earlier revision of this table has
                    -- an install-wide UNIQUE(phone) and no added_by.
                    ALTER TABLE rca_notification_phones ADD COLUMN IF NOT EXISTS added_by VARCHAR(1000);
                    ALTER TABLE rca_notification_phones DROP CONSTRAINT IF EXISTS rca_notification_phones_phone_key;

                    CREATE INDEX IF NOT EXISTS idx_rca_phones_org ON rca_notification_phones(org_id, is_verified, is_enabled);
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_rca_phones_owner ON rca_notification_phones(user_id, phone);
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_rca_phones_confirmed ON rca_notification_phones(phone) WHERE is_verified;
                    CREATE INDEX IF NOT EXISTS idx_rca_phones_phone ON rca_notification_phones(phone);
                """,
                "splunk_alerts": """
                    CREATE TABLE IF NOT EXISTS splunk_alerts (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        alert_id VARCHAR(255),
                        alert_title TEXT,
                        alert_state VARCHAR(50),
                        search_name TEXT,
                        search_query TEXT,
                        result_count INTEGER,
                        severity VARCHAR(50),
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_splunk_alerts_user_id ON splunk_alerts(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_splunk_alerts_state ON splunk_alerts(alert_state);
                    CREATE INDEX IF NOT EXISTS idx_splunk_alerts_received_at ON splunk_alerts(received_at DESC);
                """,
                "elastic_alerts": """
                    CREATE TABLE IF NOT EXISTS elastic_alerts (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        alert_id VARCHAR(255),
                        alert_uuid VARCHAR(255),
                        alert_title TEXT,
                        alert_state VARCHAR(50),
                        rule_id VARCHAR(255),
                        rule_name TEXT,
                        rule_type VARCHAR(255),
                        action_group VARCHAR(100),
                        reason TEXT,
                        severity VARCHAR(50),
                        view_in_app_url TEXT,
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_elastic_alerts_user_id ON elastic_alerts(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_elastic_alerts_org_uuid_state ON elastic_alerts(org_id, alert_uuid, alert_state);
                    CREATE INDEX IF NOT EXISTS idx_elastic_alerts_state ON elastic_alerts(alert_state);
                    CREATE INDEX IF NOT EXISTS idx_elastic_alerts_received_at ON elastic_alerts(received_at DESC);
                """,
                "incidentio_alerts": """
                    CREATE TABLE IF NOT EXISTS incidentio_alerts (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        incident_id VARCHAR(255),
                        incident_name TEXT,
                        incident_status VARCHAR(100),
                        severity VARCHAR(50),
                        incident_type VARCHAR(255),
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE UNIQUE INDEX IF NOT EXISTS idx_incidentio_alerts_org_incident
                        ON incidentio_alerts(org_id, incident_id);
                    CREATE INDEX IF NOT EXISTS idx_incidentio_alerts_user_id
                        ON incidentio_alerts(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_incidentio_alerts_status
                        ON incidentio_alerts(incident_status);
                    CREATE INDEX IF NOT EXISTS idx_incidentio_alerts_severity
                        ON incidentio_alerts(severity);
                """,
                "jenkins_deployment_events": """
                    CREATE TABLE IF NOT EXISTS jenkins_deployment_events (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        event_type VARCHAR(50) DEFAULT 'deployment',
                        service VARCHAR(255),
                        environment VARCHAR(100),
                        result VARCHAR(50),
                        build_number INTEGER,
                        build_url TEXT,
                        commit_sha VARCHAR(64),
                        branch VARCHAR(255),
                        repository TEXT,
                        deployer VARCHAR(255),
                        duration_ms BIGINT,
                        job_name TEXT,
                        trace_id VARCHAR(64),
                        span_id VARCHAR(32),
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        provider VARCHAR(50) DEFAULT 'jenkins'
                    );

                    CREATE INDEX IF NOT EXISTS idx_jenkins_deploy_user ON jenkins_deployment_events(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_jenkins_deploy_service ON jenkins_deployment_events(service, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_jenkins_deploy_commit ON jenkins_deployment_events(commit_sha);
                    CREATE INDEX IF NOT EXISTS idx_jenkins_deploy_trace ON jenkins_deployment_events(trace_id) WHERE trace_id IS NOT NULL;
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_jenkins_deploy_dedup ON jenkins_deployment_events(user_id, COALESCE(job_name, ''), COALESCE(build_number, -1));
                """,
                "spinnaker_deployment_events": """
                    CREATE TABLE IF NOT EXISTS spinnaker_deployment_events (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        event_type VARCHAR(50) DEFAULT 'pipeline',
                        application VARCHAR(255),
                        pipeline_name VARCHAR(255),
                        execution_id VARCHAR(255),
                        execution_url TEXT,
                        status VARCHAR(50),
                        trigger_type VARCHAR(100),
                        trigger_user VARCHAR(255),
                        start_time TIMESTAMP,
                        end_time TIMESTAMP,
                        duration_ms BIGINT,
                        stages JSONB,
                        parameters JSONB,
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_spinnaker_deploy_user ON spinnaker_deployment_events(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_spinnaker_deploy_app ON spinnaker_deployment_events(application, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_spinnaker_deploy_exec ON spinnaker_deployment_events(execution_id);
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_spinnaker_deploy_dedup ON spinnaker_deployment_events(user_id, COALESCE(application, ''), COALESCE(execution_id, ''));
                """,
                "dynatrace_problems": """
                    CREATE TABLE IF NOT EXISTS dynatrace_problems (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        problem_id VARCHAR(255),
                        pid VARCHAR(255),
                        problem_title TEXT,
                        problem_state VARCHAR(50),
                        severity VARCHAR(50),
                        impact VARCHAR(50),
                        impacted_entity TEXT,
                        problem_url TEXT,
                        tags TEXT,
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_dynatrace_problems_user_id ON dynatrace_problems(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_dynatrace_problems_state ON dynatrace_problems(problem_state);
                    CREATE INDEX IF NOT EXISTS idx_dynatrace_problems_received_at ON dynatrace_problems(received_at DESC);
                """,
                # Alerts from platforms whose webhook Aurora receives through the
                # shared pipeline (services/alert_sources/ingest.py). One table for
                # all of them: they differ in payload, not in what is stored.
                "webhook_alert_events": """
                    CREATE TABLE IF NOT EXISTS webhook_alert_events (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        source VARCHAR(50) NOT NULL,
                        external_id TEXT,
                        dedupe_key TEXT NOT NULL,
                        state VARCHAR(20) NOT NULL,
                        title TEXT,
                        service TEXT,
                        severity VARCHAR(20),
                        payload JSONB NOT NULL,
                        -- when the platform says it happened (UTC); orders an open against its close
                        occurred_at TIMESTAMP,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE UNIQUE INDEX IF NOT EXISTS idx_webhook_alert_events_dedupe
                        ON webhook_alert_events(org_id, source, dedupe_key);
                    CREATE INDEX IF NOT EXISTS idx_webhook_alert_events_user
                        ON webhook_alert_events(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_webhook_alert_events_external
                        ON webhook_alert_events(org_id, source, external_id);
                """,
                "bigpanda_events": """
                    CREATE TABLE IF NOT EXISTS bigpanda_events (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        event_type VARCHAR(100),
                        incident_id VARCHAR(255),
                        incident_title TEXT,
                        incident_status VARCHAR(50),
                        incident_severity VARCHAR(100),
                        primary_property VARCHAR(255),
                        secondary_property VARCHAR(255),
                        source_system VARCHAR(255),
                        child_alert_count INTEGER DEFAULT 0,
                        payload JSONB NOT NULL,
                        received_at TIMESTAMP NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_bigpanda_events_user_id ON bigpanda_events(user_id, received_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_bigpanda_events_incident_id ON bigpanda_events(incident_id);
                    CREATE INDEX IF NOT EXISTS idx_bigpanda_events_status ON bigpanda_events(incident_status);
                    CREATE INDEX IF NOT EXISTS idx_bigpanda_events_received_at ON bigpanda_events(received_at DESC);
                """,
                "kubectl_agent_tokens": """
                    CREATE TABLE IF NOT EXISTS kubectl_agent_tokens (
                        id SERIAL PRIMARY KEY,
                        token VARCHAR(128) UNIQUE NOT NULL,
                        user_id TEXT NOT NULL,
                        org_id VARCHAR(255),
                        cluster_name TEXT,
                        cluster_id TEXT,
                        created_at TIMESTAMP DEFAULT NOW(),
                        last_connected_at TIMESTAMP,
                        expires_at TIMESTAMP,
                        status TEXT DEFAULT 'active' CHECK (status IN ('active', 'revoked', 'expired')),
                        notes TEXT
                    );

                    CREATE INDEX IF NOT EXISTS idx_kubectl_tokens_user ON kubectl_agent_tokens(user_id);
                    CREATE INDEX IF NOT EXISTS idx_kubectl_tokens_token ON kubectl_agent_tokens(token);
                    CREATE INDEX IF NOT EXISTS idx_kubectl_tokens_status ON kubectl_agent_tokens(status);
                """,
                "infrastructure_context": """
                    CREATE TABLE IF NOT EXISTS infrastructure_context (
                        org_id VARCHAR(255) PRIMARY KEY,
                        content TEXT NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                """,
                "mcp_tokens": """
                    CREATE TABLE IF NOT EXISTS mcp_tokens (
                        id SERIAL PRIMARY KEY,
                        token VARCHAR(128) UNIQUE NOT NULL,
                        user_id TEXT NOT NULL,
                        org_id VARCHAR(255),
                        name TEXT,
                        created_at TIMESTAMP DEFAULT NOW(),
                        last_used_at TIMESTAMP,
                        expires_at TIMESTAMP,
                        status TEXT DEFAULT 'active' CHECK (status IN ('active', 'revoked', 'expired')),
                        access TEXT NOT NULL DEFAULT 'full'
                    );

                    -- 'full' acts with the owner's role; 'read_only' is capped at viewer.
                    ALTER TABLE mcp_tokens ADD COLUMN IF NOT EXISTS access TEXT NOT NULL DEFAULT 'full';
                    -- What the token is for, written by the admin who made it.
                    ALTER TABLE mcp_tokens ADD COLUMN IF NOT EXISTS note TEXT;
                    -- The admin who was given its secret, when that is not its owner: set when an
                    -- admin makes or rotates a member's token, cleared when the owner rotates it.
                    ALTER TABLE mcp_tokens ADD COLUMN IF NOT EXISTS issued_by TEXT;

                    CREATE INDEX IF NOT EXISTS idx_mcp_tokens_token ON mcp_tokens(token);
                    CREATE INDEX IF NOT EXISTS idx_mcp_tokens_user ON mcp_tokens(user_id);
                """,
                # One row per MCP tool call or resource read, by token (aurora_mcp/activity.py).
                # "limited" marks a minute in which the token was over its call limit.
                # No arguments or results: only what ran, how it ended, how long.
                "mcp_token_calls": """
                    CREATE TABLE IF NOT EXISTS mcp_token_calls (
                        id BIGSERIAL PRIMARY KEY,
                        token_id INTEGER NOT NULL REFERENCES mcp_tokens(id) ON DELETE CASCADE,
                        org_id VARCHAR(255) NOT NULL,
                        user_id TEXT NOT NULL,
                        tool TEXT NOT NULL,
                        outcome TEXT NOT NULL CHECK (outcome IN ('ok', 'error', 'refused', 'limited')),
                        duration_ms INTEGER,
                        called_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );

                    CREATE INDEX IF NOT EXISTS idx_mcp_token_calls_org_time ON mcp_token_calls(org_id, called_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_mcp_token_calls_token_time ON mcp_token_calls(token_id, called_at DESC);
                    -- Rare outcomes (errors, limit hits) are found without reading the whole history.
                    CREATE INDEX IF NOT EXISTS idx_mcp_token_calls_org_outcome_time ON mcp_token_calls(org_id, outcome, called_at DESC);
                """,
                # One user's own credential for one per-user (Entra) custom MCP
                # server (connectors/mcp_connector/entra.py). The secret is in Vault.
                "mcp_user_credentials": """
                    CREATE TABLE IF NOT EXISTS mcp_user_credentials (
                        id SERIAL PRIMARY KEY,
                        org_id VARCHAR(255) NOT NULL,
                        user_id VARCHAR(255) NOT NULL,
                        label VARCHAR(64) NOT NULL,
                        -- New on every sign-in, so a cached token or a refresh in flight for a
                        -- revoked or replaced link can never pass as the current one.
                        link_id VARCHAR(64) NOT NULL,
                        secret_ref VARCHAR(512) NOT NULL,
                        server_url TEXT NOT NULL,
                        client_id VARCHAR(255) NOT NULL,
                        status VARCHAR(16) NOT NULL DEFAULT 'linked',
                        last_used_at TIMESTAMP,
                        created_at TIMESTAMP DEFAULT NOW(),
                        updated_at TIMESTAMP DEFAULT NOW(),
                        UNIQUE (org_id, user_id, label)
                    );
                """,
                # Secrets whose database rows are already deleted. Queued in the same
                # transaction as the delete and removed once the secrets backend has
                # deleted them, so a backend outage leaves them to retry instead of
                # orphaned (utils/secrets/pending_deletions.py). References only.
                "pending_secret_deletions": """
                    CREATE TABLE IF NOT EXISTS pending_secret_deletions (
                        secret_ref VARCHAR(512) PRIMARY KEY,
                        queued_at TIMESTAMP DEFAULT NOW(),
                        attempts INTEGER NOT NULL DEFAULT 0
                    );
                """,
                # A laptop running the aurora CLI. It runs Aurora's read-only commands
                # with the engineer's own login and returns the output
                # (services/laptop). Only a hash of its token is stored.
                "laptop_installs": """
                    CREATE TABLE IF NOT EXISTS laptop_installs (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        org_id VARCHAR(255) NOT NULL,
                        user_id VARCHAR(255) NOT NULL,
                        token_hash VARCHAR(64) NOT NULL UNIQUE,
                        name VARCHAR(255),
                        platform VARCHAR(64),
                        cli_version VARCHAR(32),
                        agent VARCHAR(64),
                        inventory JSONB NOT NULL DEFAULT '{}'::jsonb,
                        inventory_at TIMESTAMPTZ,
                        status VARCHAR(16) NOT NULL DEFAULT 'active'
                            CHECK (status IN ('active', 'revoked')),
                        shared BOOLEAN NOT NULL DEFAULT FALSE,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        last_seen_at TIMESTAMPTZ
                    );
                    -- A laptop runs commands for its owner only, unless the owner shares it.
                    ALTER TABLE laptop_installs ADD COLUMN IF NOT EXISTS shared BOOLEAN NOT NULL DEFAULT FALSE;
                    CREATE INDEX IF NOT EXISTS idx_laptop_installs_org
                        ON laptop_installs(org_id) WHERE status = 'active';
                """,
                # Which finished investigations a laptop has already been told about.
                "laptop_deliveries": """
                    CREATE TABLE IF NOT EXISTS laptop_deliveries (
                        install_id UUID NOT NULL,
                        org_id VARCHAR(255) NOT NULL,
                        incident_id UUID NOT NULL,
                        delivered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        PRIMARY KEY (install_id, incident_id)
                    );
                    CREATE INDEX IF NOT EXISTS idx_laptop_deliveries_org
                        ON laptop_deliveries(org_id);
                """,
                # Whose laptops are told about a finished investigation
                # (services/laptop/finding_routes.py). No decided_at: the choice
                # is still open. No user_ids: every laptop of the org.
                "laptop_finding_routes": """
                    CREATE TABLE IF NOT EXISTS laptop_finding_routes (
                        incident_id UUID PRIMARY KEY,
                        org_id VARCHAR(255) NOT NULL,
                        user_ids TEXT[],
                        opened_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        decided_at TIMESTAMPTZ
                    );
                    CREATE INDEX IF NOT EXISTS idx_laptop_finding_routes_org
                        ON laptop_finding_routes(org_id);
                """,
                # An org the CLI created with no sign-up, and the code that lets a
                # signed-in person take it over. Looked up before any org context
                # exists, so it is not RLS-protected (like org_invitations).
                "laptop_claims": """
                    CREATE TABLE IF NOT EXISTS laptop_claims (
                        org_id VARCHAR(255) PRIMARY KEY,
                        placeholder_user_id VARCHAR(255) NOT NULL,
                        code_hash VARCHAR(64) NOT NULL UNIQUE,
                        expires_at TIMESTAMPTZ NOT NULL,
                        code_expires_at TIMESTAMPTZ,
                        claimed_at TIMESTAMPTZ,
                        claimed_by VARCHAR(255),
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    -- expires_at: when the unclaimed org stops working.
                    -- code_expires_at: when the claim link stops working; the
                    -- laptop asks for a new one (aurora claim).
                    ALTER TABLE laptop_claims ADD COLUMN IF NOT EXISTS code_expires_at TIMESTAMPTZ;
                """,
                "active_kubectl_connections": """
                    CREATE TABLE IF NOT EXISTS active_kubectl_connections (
                        id SERIAL PRIMARY KEY,
                        token VARCHAR(128) NOT NULL,
                        cluster_id TEXT NOT NULL UNIQUE,
                        connected_at TIMESTAMP DEFAULT NOW(),
                        last_heartbeat TIMESTAMP DEFAULT NOW(),
                        agent_version TEXT,
                        k8s_context TEXT,
                        status TEXT DEFAULT 'active' CHECK (status IN ('active', 'stale'))
                    );

                    CREATE INDEX IF NOT EXISTS idx_kubectl_connections_token ON active_kubectl_connections(token);
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_kubectl_connections_cluster_id ON active_kubectl_connections(cluster_id);
                """,
                "kubeconfig_clusters": """
                    CREATE TABLE IF NOT EXISTS kubeconfig_clusters (
                        id SERIAL PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        org_id VARCHAR(255),
                        cluster_id TEXT NOT NULL UNIQUE,
                        context_name TEXT NOT NULL,
                        cluster_name TEXT NOT NULL,
                        server_url TEXT,
                        namespace TEXT,
                        vault_provider TEXT NOT NULL,
                        is_active BOOLEAN DEFAULT TRUE,
                        created_at TIMESTAMPTZ DEFAULT NOW(),
                        updated_at TIMESTAMPTZ DEFAULT NOW()
                    );

                    CREATE INDEX IF NOT EXISTS idx_kubeconfig_clusters_user ON kubeconfig_clusters(user_id);
                    CREATE INDEX IF NOT EXISTS idx_kubeconfig_clusters_org ON kubeconfig_clusters(org_id);
                """,
                "users": """
                    CREATE TABLE IF NOT EXISTS users (
                        id VARCHAR(255) PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
                        email VARCHAR(255) NOT NULL UNIQUE,
                        password_hash VARCHAR(255) NOT NULL,
                        name VARCHAR(255),
                        org_id VARCHAR(255),
                        must_change_password BOOLEAN DEFAULT FALSE,
                        created_at TIMESTAMP DEFAULT NOW(),
                        updated_at TIMESTAMP DEFAULT NOW()
                    );

                    CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
                """,
                "organizations": """
                    CREATE TABLE IF NOT EXISTS organizations (
                        id VARCHAR(255) PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
                        name VARCHAR(255) NOT NULL,
                        slug VARCHAR(255) NOT NULL UNIQUE,
                        created_by VARCHAR(255) REFERENCES users(id),
                        onboarding_completed BOOLEAN DEFAULT FALSE,
                        created_at TIMESTAMP DEFAULT NOW(),
                        updated_at TIMESTAMP DEFAULT NOW()
                    );

                    CREATE INDEX IF NOT EXISTS idx_organizations_slug ON organizations(slug);
                """,
                "onboarding_selections": """
                    CREATE TABLE IF NOT EXISTS onboarding_selections (
                        id VARCHAR(255) PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
                        org_id VARCHAR(255) NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                        user_id VARCHAR(255) NOT NULL REFERENCES users(id),
                        selected_connectors TEXT[] NOT NULL DEFAULT '{}',
                        created_at TIMESTAMP DEFAULT NOW()
                    );

                    CREATE UNIQUE INDEX IF NOT EXISTS idx_onboarding_selections_org
                        ON onboarding_selections(org_id);
                """,
                "org_command_policies": """
                    CREATE TABLE IF NOT EXISTS org_command_policies (
                        id SERIAL PRIMARY KEY,
                        org_id VARCHAR(255) NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                        mode VARCHAR(20) NOT NULL CHECK (mode IN ('allow', 'deny')),
                        pattern TEXT NOT NULL,
                        description TEXT,
                        priority INT DEFAULT 0,
                        enabled BOOLEAN DEFAULT true,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_by VARCHAR(255),
                        source VARCHAR(20) DEFAULT 'custom' NOT NULL,
                        scope VARCHAR(20) NOT NULL DEFAULT 'agent',
                        UNIQUE(org_id, mode, pattern, source)
                    );
                    CREATE INDEX IF NOT EXISTS idx_ocp_org
                        ON org_command_policies(org_id);
                """,
                "org_tool_permissions": """
                    CREATE TABLE IF NOT EXISTS org_tool_permissions (
                        id SERIAL PRIMARY KEY,
                        org_id VARCHAR(255) NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                        tool_key VARCHAR(100) NOT NULL,
                        enabled BOOLEAN NOT NULL DEFAULT false,
                        updated_by VARCHAR(255),
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(org_id, tool_key)
                    );
                    CREATE INDEX IF NOT EXISTS idx_otp_org
                        ON org_tool_permissions(org_id);
                """,
                "org_connector_access": """
                    CREATE TABLE IF NOT EXISTS org_connector_access (
                        org_id VARCHAR(255) NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                        team_id VARCHAR(255) NOT NULL DEFAULT '',
                        connector VARCHAR(128) NOT NULL,
                        scope_id VARCHAR(256) NOT NULL DEFAULT '',
                        credential VARCHAR(64) NOT NULL DEFAULT '',
                        role VARCHAR(50) NOT NULL,
                        updated_by VARCHAR(255),
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (org_id, team_id, connector, scope_id, credential, role)
                    );
                """,
                "org_teams": """
                    CREATE TABLE IF NOT EXISTS org_teams (
                        id VARCHAR(255) PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        org_id VARCHAR(255) NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                        name VARCHAR(80) NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE (org_id, name)
                    );
                """,
                "org_team_members": """
                    CREATE TABLE IF NOT EXISTS org_team_members (
                        org_id VARCHAR(255) NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                        team_id VARCHAR(255) NOT NULL REFERENCES org_teams(id) ON DELETE CASCADE,
                        user_id VARCHAR(255) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        PRIMARY KEY (team_id, user_id)
                    );
                """,
                "org_team_grants": """
                    CREATE TABLE IF NOT EXISTS org_team_grants (
                        org_id VARCHAR(255) NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                        team_id VARCHAR(255) NOT NULL REFERENCES org_teams(id) ON DELETE CASCADE,
                        connector VARCHAR(128) NOT NULL,
                        scope_id VARCHAR(256) NOT NULL DEFAULT '',
                        PRIMARY KEY (team_id, connector, scope_id)
                    );
                """,
                "sqlserver_queries": """
                    CREATE TABLE IF NOT EXISTS sqlserver_queries (
                        id SERIAL PRIMARY KEY,
                        org_id VARCHAR(255) NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                        name VARCHAR(80) NOT NULL,
                        description TEXT NOT NULL DEFAULT '',
                        sql_text TEXT NOT NULL,
                        params JSONB NOT NULL DEFAULT '[]'::jsonb,
                        databases JSONB NOT NULL DEFAULT '[]'::jsonb,
                        created_by VARCHAR(255) NOT NULL,
                        updated_by VARCHAR(255) NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    -- The databases a query may run on; empty is every one.
                    ALTER TABLE sqlserver_queries
                        ADD COLUMN IF NOT EXISTS databases JSONB NOT NULL DEFAULT '[]'::jsonb;
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_sqlserver_queries_org_name
                        ON sqlserver_queries (org_id, lower(name));
                """,
                "org_invitations": """
                    CREATE TABLE IF NOT EXISTS org_invitations (
                        id VARCHAR(255) PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
                        org_id VARCHAR(255) NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                        email VARCHAR(255) NOT NULL,
                        role VARCHAR(50) DEFAULT 'viewer',
                        invited_by VARCHAR(255) NOT NULL REFERENCES users(id),
                        status VARCHAR(20) DEFAULT 'pending',
                        created_at TIMESTAMP DEFAULT NOW(),
                        expires_at TIMESTAMP DEFAULT (NOW() + INTERVAL '7 days'),
                        UNIQUE(org_id, email)
                    );

                    CREATE INDEX IF NOT EXISTS idx_org_invitations_org_id ON org_invitations(org_id);
                    CREATE INDEX IF NOT EXISTS idx_org_invitations_email ON org_invitations(email);
                """,
                # SAML SSO. Read before any session exists (domain discovery,
                # ACS), so these are not RLS-protected — like organizations.
                "org_sso_configs": """
                    CREATE TABLE IF NOT EXISTS org_sso_configs (
                        org_id VARCHAR(255) PRIMARY KEY REFERENCES organizations(id) ON DELETE CASCADE,
                        idp_entity_id TEXT NOT NULL,
                        idp_sso_url TEXT NOT NULL,
                        idp_x509_cert TEXT NOT NULL,
                        default_role VARCHAR(50) NOT NULL DEFAULT 'viewer',
                        enabled BOOLEAN NOT NULL DEFAULT FALSE,
                        require_sso BOOLEAN NOT NULL DEFAULT FALSE,
                        updated_by VARCHAR(255) REFERENCES users(id) ON DELETE SET NULL,
                        created_at TIMESTAMP DEFAULT NOW(),
                        updated_at TIMESTAMP DEFAULT NOW()
                    );
                """,
                # Several orgs may claim a domain, but only one can verify it:
                # the verified owner is who SSO discovery routes that domain to.
                "org_sso_domains": """
                    CREATE TABLE IF NOT EXISTS org_sso_domains (
                        id VARCHAR(255) PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
                        org_id VARCHAR(255) NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                        domain VARCHAR(253) NOT NULL,
                        verification_token VARCHAR(64) NOT NULL,
                        verified_at TIMESTAMP,
                        created_at TIMESTAMP DEFAULT NOW(),
                        UNIQUE(org_id, domain)
                    );

                    CREATE UNIQUE INDEX IF NOT EXISTS idx_org_sso_domains_verified
                        ON org_sso_domains(domain) WHERE verified_at IS NOT NULL;
                """,
                # Outstanding AuthnRequest IDs; the ACS burns one per response
                # so an assertion can't be replayed or posted to another org.
                "saml_requests": """
                    CREATE TABLE IF NOT EXISTS saml_requests (
                        request_id VARCHAR(255) PRIMARY KEY,
                        org_id VARCHAR(255) NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                        expires_at TIMESTAMP NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_saml_requests_expires ON saml_requests(expires_at);
                """,
                # SCIM provisioning: one bearer token per org, stored as a digest.
                # Looked up by the token before any org is known, so not
                # RLS-protected. A row here is what "SCIM is on" means.
                "org_scim_tokens": """
                    CREATE TABLE IF NOT EXISTS org_scim_tokens (
                        org_id VARCHAR(255) PRIMARY KEY REFERENCES organizations(id) ON DELETE CASCADE,
                        token_digest VARCHAR(80) NOT NULL UNIQUE,
                        created_by VARCHAR(255) REFERENCES users(id) ON DELETE SET NULL,
                        created_at TIMESTAMP DEFAULT NOW(),
                        last_used_at TIMESTAMP
                    );
                """,
                # An alert webhook's address carries the id of whoever set it
                # up. When that member is removed, this says which admin now
                # holds what they connected, so the address keeps working.
                # Read before any org is known, so not RLS-protected.
                "removed_member_heirs": """
                    CREATE TABLE IF NOT EXISTS removed_member_heirs (
                        user_id VARCHAR(255) PRIMARY KEY,
                        org_id VARCHAR(255) NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                        heir_user_id VARCHAR(255) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        removed_at TIMESTAMP DEFAULT NOW()
                    );
                    CREATE INDEX IF NOT EXISTS idx_removed_member_heirs_heir ON removed_member_heirs(heir_user_id);
                """,
                "knowledge_base_memory": """
                    CREATE TABLE IF NOT EXISTS knowledge_base_memory (
                        id SERIAL PRIMARY KEY,
                        user_id VARCHAR(1000) NOT NULL,
                        org_id VARCHAR(255),
                        content TEXT NOT NULL DEFAULT '',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(user_id, org_id)
                    );

                    CREATE INDEX IF NOT EXISTS idx_kb_memory_user_id ON knowledge_base_memory(user_id);
                    CREATE INDEX IF NOT EXISTS idx_kb_memory_org_id ON knowledge_base_memory(org_id, updated_at DESC);
                """,
                "knowledge_base_documents": """
                    CREATE TABLE IF NOT EXISTS knowledge_base_documents (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        user_id VARCHAR(1000) NOT NULL,
                        org_id VARCHAR(255),
                        filename VARCHAR(500) NOT NULL,
                        original_filename VARCHAR(500) NOT NULL,
                        file_type VARCHAR(50) NOT NULL,
                        file_size_bytes BIGINT NOT NULL,
                        status VARCHAR(50) NOT NULL DEFAULT 'uploading',
                        error_message TEXT,
                        chunk_count INTEGER DEFAULT 0,
                        storage_path VARCHAR(1000),
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(user_id, filename)
                    );

                    CREATE INDEX IF NOT EXISTS idx_kb_documents_user_id ON knowledge_base_documents(user_id);
                    CREATE INDEX IF NOT EXISTS idx_kb_documents_status ON knowledge_base_documents(status);
                """,
                "postmortems": """
                    CREATE TABLE IF NOT EXISTS postmortems (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        incident_id UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        content TEXT,
                        generated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        confluence_page_id TEXT,
                        confluence_page_url TEXT,
                        confluence_exported_at TIMESTAMP,
                        notion_page_id TEXT,
                        notion_page_url TEXT,
                        notion_exported_at TIMESTAMP,
                        notion_database_id TEXT,
                        generation_session_id VARCHAR(255),
                        current_version_id UUID
                    );

                    CREATE UNIQUE INDEX IF NOT EXISTS idx_postmortems_incident_id ON postmortems(incident_id);
                    CREATE UNIQUE INDEX IF NOT EXISTS postmortems_incident_id_unique ON postmortems(incident_id);
                    CREATE INDEX IF NOT EXISTS idx_postmortems_user_id ON postmortems(user_id);
                """,
                "artifacts": """
                    CREATE TABLE IF NOT EXISTS artifacts (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        org_id VARCHAR(255) NOT NULL,
                        user_id VARCHAR(255) NOT NULL,
                        title VARCHAR(500) NOT NULL,
                        content TEXT,
                        category VARCHAR(50) NOT NULL,
                        description TEXT,
                        last_edited_by VARCHAR(20) NOT NULL DEFAULT 'agent',
                        last_edited_by_name VARCHAR(255),
                        current_version_id UUID,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """,
                "artifact_versions": """
                    CREATE TABLE IF NOT EXISTS artifact_versions (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        artifact_id UUID NOT NULL REFERENCES artifacts(id) ON DELETE CASCADE,
                        org_id VARCHAR(255) NOT NULL,
                        user_id VARCHAR(255) NOT NULL,
                        content TEXT NOT NULL,
                        version_number INTEGER NOT NULL DEFAULT 1,
                        source VARCHAR(50) NOT NULL DEFAULT 'agent',
                        generation_session_id VARCHAR(255),
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE UNIQUE INDEX IF NOT EXISTS idx_artifact_versions_artifact
                        ON artifact_versions(artifact_id, version_number DESC);
                    CREATE INDEX IF NOT EXISTS idx_artifact_versions_org ON artifact_versions(org_id);
                """,
                # Personal memory (services/memory/personal.py): notes that belong
                # to one person. Not in ``artifacts`` on purpose: every query there
                # is by org, and one that forgot an owner filter would show a
                # person's notes to the whole org.
                "user_memories": """
                    CREATE TABLE IF NOT EXISTS user_memories (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        org_id VARCHAR(255) NOT NULL,
                        -- The notes go with the person, and a write that lands
                        -- after the person was removed is refused.
                        user_id VARCHAR(255) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        title VARCHAR(500) NOT NULL,
                        description TEXT,
                        content TEXT,
                        last_edited_by VARCHAR(20) NOT NULL DEFAULT 'agent',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE (org_id, user_id, title)
                    );
                """,
                "incident_lifecycle_events": """
                    CREATE TABLE IF NOT EXISTS incident_lifecycle_events (
                        id SERIAL PRIMARY KEY,
                        incident_id UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        event_type VARCHAR(50) NOT NULL,
                        previous_value VARCHAR(50),
                        new_value VARCHAR(50),
                        metadata JSONB DEFAULT '{}'::jsonb,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_lifecycle_incident ON incident_lifecycle_events(incident_id, created_at);
                    CREATE INDEX IF NOT EXISTS idx_lifecycle_user ON incident_lifecycle_events(user_id, created_at DESC);
                """,
                "rca_findings": """
                    CREATE TABLE IF NOT EXISTS rca_findings (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        incident_id UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
                        agent_id VARCHAR(64) NOT NULL,
                        role_name VARCHAR(128) NOT NULL,
                        purpose TEXT NOT NULL,
                        status VARCHAR(20) NOT NULL DEFAULT 'running',
                        wave INTEGER NOT NULL DEFAULT 1,
                        storage_uri TEXT,
                        current_action TEXT,
                        self_assessed_strength VARCHAR(20),
                        tools_used JSONB DEFAULT '[]'::jsonb,
                        citations JSONB DEFAULT '[]'::jsonb,
                        follow_ups_suggested JSONB DEFAULT '[]'::jsonb,
                        tool_call_history JSONB DEFAULT '[]'::jsonb,
                        child_session_id VARCHAR(255),
                        error_message TEXT,
                        started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        completed_at TIMESTAMP,
                        org_id VARCHAR(255),
                        user_id VARCHAR(255) NOT NULL
                    );

                    CREATE UNIQUE INDEX IF NOT EXISTS idx_rca_findings_incident_agent
                    ON rca_findings(incident_id, agent_id);
                    CREATE INDEX IF NOT EXISTS idx_rca_findings_incident_status
                    ON rca_findings(incident_id, status);
                    CREATE INDEX IF NOT EXISTS idx_rca_findings_org_started
                    ON rca_findings(org_id, started_at DESC);
                """,
                # One row per recurrence-detection check (root-cause dedup layer 1).
                # claimed_recurrence_of is the agent's verbatim claim (may be garbage,
                # kept for audit); accepted_recurrence_of is the server-validated id.
                # The unique (incident_id, decision_point) index makes Celery retries
                # idempotent: a re-run sees the existing row and skips the check.
                "recurrence_verdicts": """
                    CREATE TABLE IF NOT EXISTS recurrence_verdicts (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        incident_id UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
                        user_id VARCHAR(255) NOT NULL,
                        org_id VARCHAR(255),
                        decision_point VARCHAR(10) NOT NULL DEFAULT 'after',
                        mode VARCHAR(10) NOT NULL,
                        claimed_recurrence_of TEXT,
                        accepted_recurrence_of UUID REFERENCES incidents(id) ON DELETE SET NULL,
                        reasoning TEXT,
                        correlator_score FLOAT,
                        folded BOOLEAN NOT NULL DEFAULT FALSE,
                        reject_reason VARCHAR(30),
                        elapsed_ms INTEGER,
                        model VARCHAR(100),
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE UNIQUE INDEX IF NOT EXISTS idx_recurrence_verdicts_incident_point
                        ON recurrence_verdicts(incident_id, decision_point);
                    CREATE INDEX IF NOT EXISTS idx_recurrence_verdicts_org_created
                        ON recurrence_verdicts(org_id, created_at DESC);
                """,
                "audit_log": """
                    CREATE TABLE IF NOT EXISTS audit_log (
                        id SERIAL PRIMARY KEY,
                        org_id VARCHAR(255) NOT NULL,
                        user_id VARCHAR(255) NOT NULL,
                        action VARCHAR(100) NOT NULL,
                        resource_type VARCHAR(100) NOT NULL,
                        resource_id VARCHAR(255),
                        detail JSONB DEFAULT '{}'::jsonb,
                        ip_address VARCHAR(45),
                        user_agent TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );

                    CREATE INDEX IF NOT EXISTS idx_audit_log_org_created ON audit_log(org_id, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_audit_log_action ON audit_log(org_id, action);
                """,
                "actions": """
                    CREATE TABLE IF NOT EXISTS actions (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        org_id VARCHAR(255) NOT NULL,
                        created_by VARCHAR(255) NOT NULL,
                        name VARCHAR(255) NOT NULL,
                        description TEXT,
                        instructions TEXT NOT NULL,
                        trigger_type VARCHAR(50) NOT NULL DEFAULT 'manual',
                        trigger_config JSONB DEFAULT '{}',
                        mode VARCHAR(20) NOT NULL DEFAULT 'agent',
                        enabled BOOLEAN NOT NULL DEFAULT true,
                        is_system BOOLEAN NOT NULL DEFAULT false,
                        system_key VARCHAR(100),
                        default_instructions TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE INDEX IF NOT EXISTS idx_actions_org ON actions(org_id);
                    CREATE INDEX IF NOT EXISTS idx_actions_trigger ON actions(org_id, trigger_type, enabled);
                """,
                "action_runs": """
                    CREATE TABLE IF NOT EXISTS action_runs (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        action_id UUID NOT NULL REFERENCES actions(id) ON DELETE CASCADE,
                        org_id VARCHAR(255) NOT NULL,
                        user_id VARCHAR(255) NOT NULL,
                        chat_session_id VARCHAR(255),
                        incident_id UUID,
                        status VARCHAR(32) NOT NULL DEFAULT 'pending',
                        trigger_context JSONB DEFAULT '{}',
                        started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        completed_at TIMESTAMP,
                        error TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_action_runs_action ON action_runs(action_id);
                    CREATE INDEX IF NOT EXISTS idx_action_runs_status ON action_runs(org_id, status);
                """,
                # A monitor's checks (services/actions/monitor_checks.py): read-only commands
                # Aurora runs with no model between the monitor's runs. One row per monitor.
                #   study_mark  -- the mark of the study they were written from; a new study replaces them
                #   state       -- writing, ready, or none (the writer saved nothing)
                #   tries       -- writers started for this study_mark
                #   commands    -- [{name, provider, target, command, window_seconds, assertion}]
                #   beat_at     -- when the last heartbeat ran
                #   seen        -- names already counted for a run, until they read healthy again
                #   strikes     -- {name: runs started for nothing in a row}
                #   errors      -- {name: heartbeats in a row it could not run}
                #   to_fix      -- {name: {read, ran, verdict, sent}}: checks waiting for a fixer run, and
                #                  those that could not run and were given to one (sent)
                #   lost        -- the connections none of whose checks can run, each counted for one run
                #   look_again  -- a fixer found a check was right: one run on the main model is owed
                #   fixing, fixing_at -- the fixer run that is going, and since when
                #   fixes       -- when fixers started, for the last 24 hours
                "monitor_checks": """
                    CREATE TABLE IF NOT EXISTS monitor_checks (
                        action_id UUID PRIMARY KEY REFERENCES actions(id) ON DELETE CASCADE,
                        org_id VARCHAR(255) NOT NULL,
                        study_mark VARCHAR(16) NOT NULL,
                        state VARCHAR(16) NOT NULL DEFAULT 'writing',
                        tries INTEGER NOT NULL DEFAULT 1,
                        commands JSONB NOT NULL DEFAULT '[]'::jsonb,
                        seen JSONB NOT NULL DEFAULT '[]'::jsonb,
                        strikes JSONB NOT NULL DEFAULT '{}'::jsonb,
                        errors JSONB NOT NULL DEFAULT '{}'::jsonb,
                        to_fix JSONB NOT NULL DEFAULT '{}'::jsonb,
                        lost JSONB NOT NULL DEFAULT '[]'::jsonb,
                        look_again BOOLEAN NOT NULL DEFAULT FALSE,
                        fixing VARCHAR(80),
                        fixing_at TIMESTAMPTZ,
                        fixes JSONB NOT NULL DEFAULT '[]'::jsonb,
                        beat_at TIMESTAMPTZ,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    CREATE INDEX IF NOT EXISTS idx_monitor_checks_due ON monitor_checks(state, beat_at);
                    ALTER TABLE monitor_checks
                        ADD COLUMN IF NOT EXISTS errors JSONB NOT NULL DEFAULT '{}'::jsonb,
                        ADD COLUMN IF NOT EXISTS to_fix JSONB NOT NULL DEFAULT '{}'::jsonb,
                        ADD COLUMN IF NOT EXISTS lost JSONB NOT NULL DEFAULT '[]'::jsonb,
                        ADD COLUMN IF NOT EXISTS look_again BOOLEAN NOT NULL DEFAULT FALSE;
                """,
                # What the run after discovery made or skipped (services/actions/auto_monitors.py).
                #   kind       -- monitor (one it made), gone (one deleted because its service was gone), run (one
                #                 per run, naming its chat), deleted (one a person made by hand and deleted), or
                #                 from the last run: idle (a service skipped) and unreadable (an account it
                #                 could not read; kept until it was read, once the channel was told)
                #   action_id  -- the monitor. No foreign key: the row outlives a monitor a person
                #                 deleted, so that it is not made again
                #   session_id -- the run that wrote the row
                #   missed, missed_at -- runs 20 hours or more apart that did not find the service, and the last one counted
                #   asked_at, answer  -- the Slack question about a service that is gone: asked once; delete or keep.
                #                 For unreadable, asked_at is when the channel was told
                #   parent_id  -- for the monitor of one part of a system: the system's monitor (actions.id)
                #   details    -- a part: {part: its name in the study}; a system: {left_out: [parts there was no
                #                 room for]}; a run: {found, covered: how many systems it found, and had alerts}
                "auto_monitors": """
                    CREATE TABLE IF NOT EXISTS auto_monitors (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        org_id VARCHAR(255) NOT NULL,
                        kind VARCHAR(16) NOT NULL DEFAULT 'monitor',
                        service VARCHAR(255) NOT NULL,
                        account VARCHAR(255) NOT NULL DEFAULT '',
                        why TEXT NOT NULL DEFAULT '',
                        action_id UUID,
                        session_id VARCHAR(255),
                        missed INTEGER NOT NULL DEFAULT 0,
                        missed_at TIMESTAMPTZ,
                        asked_at TIMESTAMPTZ,
                        answer VARCHAR(16),
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_auto_monitors_service
                        ON auto_monitors(org_id, kind, lower(service));
                    ALTER TABLE auto_monitors
                        ADD COLUMN IF NOT EXISTS parent_id UUID,
                        ADD COLUMN IF NOT EXISTS details JSONB NOT NULL DEFAULT '{}'::jsonb;
                """,
                # Detection memory (services/detection). A check is a read-only command
                # plus an assertion on its output, run on a schedule with no model.
                #
                # state values (VARCHAR + documented set, as elsewhere in this module):
                #   silent  -- runs and records; a failure reaches no one
                #   proven  -- its record earned it the right to open a case
                #   retired -- no longer runs; record and revisions are kept
                #
                # claimed_at marks a run in flight so overlapping scheduler ticks do
                # not run the same check twice. TIMESTAMPTZ because these columns are
                # compared against NOW() in SQL.
                "detection_checks": """
                    CREATE TABLE IF NOT EXISTS detection_checks (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        org_id VARCHAR(255) NOT NULL,
                        created_by VARCHAR(255) NOT NULL,
                        name VARCHAR(255) NOT NULL,
                        state VARCHAR(16) NOT NULL DEFAULT 'silent',
                        revision INTEGER NOT NULL DEFAULT 1,
                        origin JSONB NOT NULL DEFAULT '{}'::jsonb,
                        prediction TEXT NOT NULL,
                        asset VARCHAR(512) NOT NULL,
                        pattern VARCHAR(128) NOT NULL,
                        provider VARCHAR(32) NOT NULL,
                        target VARCHAR(255) NOT NULL DEFAULT '',
                        command TEXT NOT NULL,
                        assertion JSONB NOT NULL,
                        interval_seconds INTEGER NOT NULL DEFAULT 900,
                        window_seconds INTEGER NOT NULL DEFAULT 0,
                        lag_seconds INTEGER NOT NULL DEFAULT 0,
                        paused_at TIMESTAMPTZ,
                        paused_reason TEXT,
                        run_count INTEGER NOT NULL DEFAULT 0,
                        fail_count INTEGER NOT NULL DEFAULT 0,
                        error_count INTEGER NOT NULL DEFAULT 0,
                        consecutive_errors INTEGER NOT NULL DEFAULT 0,
                        hit_count INTEGER NOT NULL DEFAULT 0,
                        false_fire_count INTEGER NOT NULL DEFAULT 0,
                        consecutive_false_fires INTEGER NOT NULL DEFAULT 0,
                        revision_false_fires INTEGER NOT NULL DEFAULT 0,
                        last_status VARCHAR(16),
                        last_observed TEXT,
                        last_run_at TIMESTAMPTZ,
                        claimed_at TIMESTAMPTZ,
                        retired_reason TEXT,
                        error_streak INTEGER NOT NULL DEFAULT 0,
                        review_due_at TIMESTAMPTZ,
                        review_reason TEXT,
                        review_attempts INTEGER NOT NULL DEFAULT 0,
                        vouched_by VARCHAR(255),
                        title TEXT,
                        unit VARCHAR(16),
                        priority VARCHAR(16),
                        priority_set_by VARCHAR(255),
                        describe_attempts INTEGER NOT NULL DEFAULT 0,
                        retired_by VARCHAR(255),
                        retired_run_id UUID,
                        removal_suggested TEXT,
                        removal_suggested_run_id UUID,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_detection_checks_org_name
                        ON detection_checks(org_id, name);
                    CREATE INDEX IF NOT EXISTS idx_detection_checks_due
                        ON detection_checks(org_id, last_run_at) WHERE state <> 'retired';
                """,
                # One row per version of a check's definition, with why it changed.
                "detection_check_revisions": """
                    CREATE TABLE IF NOT EXISTS detection_check_revisions (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        check_id UUID NOT NULL REFERENCES detection_checks(id) ON DELETE CASCADE,
                        org_id VARCHAR(255) NOT NULL,
                        created_by VARCHAR(255) NOT NULL,
                        revision INTEGER NOT NULL,
                        definition JSONB NOT NULL,
                        reason TEXT,
                        replay JSONB,
                        source VARCHAR(50) NOT NULL DEFAULT 'agent',
                        action_run_id UUID,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_detection_check_revisions_check
                        ON detection_check_revisions(check_id, revision);
                """,
                # One row each time a check starts failing. A fire is graded later from
                # what happened next (services/detection/record.py):
                #   hit   -- an incident on the same asset was confirmed around it
                #   false -- it cleared, or the window closed, with no such incident
                # pattern and asset are copied from the check so a pattern's record
                # can be summed across checks, including retired ones.
                # incident_id is the case the fire opened or joined;
                # evidence_incident_id is the incident that proved it right.
                # nudge_* record a "worth a look" post (services/detection/attention.py).
                "detection_check_fires": """
                    CREATE TABLE IF NOT EXISTS detection_check_fires (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        check_id UUID NOT NULL REFERENCES detection_checks(id) ON DELETE CASCADE,
                        org_id VARCHAR(255) NOT NULL,
                        revision INTEGER NOT NULL,
                        pattern VARCHAR(128) NOT NULL,
                        asset VARCHAR(512) NOT NULL,
                        observed TEXT,
                        fired_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        cleared_at TIMESTAMPTZ,
                        outcome VARCHAR(16),
                        graded_at TIMESTAMPTZ,
                        incident_id UUID,
                        evidence_incident_id UUID,
                        case_claimed_at TIMESTAMPTZ,
                        opened_incident BOOLEAN NOT NULL DEFAULT FALSE,
                        nudged_at TIMESTAMPTZ,
                        nudge_channel VARCHAR(64),
                        nudge_ts VARCHAR(64),
                        nudge_clear_noted BOOLEAN NOT NULL DEFAULT FALSE,
                        nudge_clear_attempts INTEGER NOT NULL DEFAULT 0,
                        replayed BOOLEAN NOT NULL DEFAULT FALSE,
                        by_hand BOOLEAN NOT NULL DEFAULT FALSE
                    );
                    CREATE INDEX IF NOT EXISTS idx_detection_check_fires_check
                        ON detection_check_fires(check_id, fired_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_detection_check_fires_ungraded
                        ON detection_check_fires(org_id, fired_at) WHERE outcome IS NULL;
                    CREATE INDEX IF NOT EXISTS idx_detection_check_fires_pattern
                        ON detection_check_fires(org_id, pattern) WHERE outcome IS NOT NULL;
                """,
                # Problem reports Aurora read in chat (services/detection/chat_signals.py).
                # claim is the one-line statement Aurora read out of the conversation;
                # the messages and their authors are not stored. said_at is when the
                # first of them was said. status says how the report ended.
                "detection_chat_signals": """
                    CREATE TABLE IF NOT EXISTS detection_chat_signals (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        org_id VARCHAR(255) NOT NULL,
                        source VARCHAR(20) NOT NULL DEFAULT 'slack',
                        channel_id VARCHAR(64) NOT NULL,
                        message_ts VARCHAR(64) NOT NULL,
                        thread_ts VARCHAR(64),
                        message_count INTEGER NOT NULL DEFAULT 1,
                        said_at TIMESTAMPTZ NOT NULL,
                        kind VARCHAR(16) NOT NULL DEFAULT 'problem',
                        asset VARCHAR(512),
                        claim TEXT NOT NULL,
                        status VARCHAR(16) NOT NULL DEFAULT 'new',
                        status_detail TEXT,
                        severity VARCHAR(16),
                        merged_into UUID,
                        session_id VARCHAR(64),
                        confirmed_by VARCHAR(255),
                        verify_started_at TIMESTAMPTZ,
                        incident_id UUID,
                        reply TEXT,
                        reply_ts VARCHAR(64),
                        replied_at TIMESTAMPTZ,
                        pointed_at TIMESTAMPTZ,
                        related_to UUID,
                        reply_checks INTEGER NOT NULL DEFAULT 0,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_detection_chat_signals_message
                        ON detection_chat_signals(org_id, channel_id, message_ts);
                    CREATE INDEX IF NOT EXISTS idx_detection_chat_signals_asset
                        ON detection_chat_signals(org_id, lower(asset), said_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_detection_chat_signals_status
                        ON detection_chat_signals(org_id, status, said_at);
                """,
                # One row per channel Aurora reads or has been given a level for:
                # the level its line in the Slack memory gives it (NULL = the
                # slider's), how far it has been read, and whether a message just
                # arrived. last_ts is NULL until the channel's first turn.
                "detection_chat_cursors": """
                    CREATE TABLE IF NOT EXISTS detection_chat_cursors (
                        org_id VARCHAR(255) NOT NULL,
                        channel_id VARCHAR(64) NOT NULL,
                        last_ts VARCHAR(64),
                        level VARCHAR(8),
                        pending_since TIMESTAMPTZ,
                        failed_attempts INTEGER NOT NULL DEFAULT 0,
                        claimed_at TIMESTAMPTZ,
                        updated_at TIMESTAMPTZ,
                        threads JSONB NOT NULL DEFAULT '{}'::jsonb,
                        noted_ts VARCHAR(64),
                        PRIMARY KEY (org_id, channel_id)
                    );
                """,
                # One row per model call over a channel: what was read, and what the
                # per-org daily limit counts.
                "detection_chat_reads": """
                    CREATE TABLE IF NOT EXISTS detection_chat_reads (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        org_id VARCHAR(255) NOT NULL,
                        channel_id VARCHAR(64) NOT NULL,
                        messages INTEGER NOT NULL DEFAULT 0,
                        reports INTEGER NOT NULL DEFAULT 0,
                        ok BOOLEAN NOT NULL DEFAULT TRUE,
                        read_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    CREATE INDEX IF NOT EXISTS idx_detection_chat_reads_org
                        ON detection_chat_reads(org_id, read_at DESC);
                """,
                # One row while Aurora cannot run checks against a provider, so the
                # "I have lost access" message is sent once per outage, not per check.
                # One row per replay tried for an incident (services/detection/replay.py):
                # caps how often a check can be reshaped against the same incident.
                "detection_replay_attempts": """
                    CREATE TABLE IF NOT EXISTS detection_replay_attempts (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        org_id VARCHAR(255) NOT NULL,
                        incident_id UUID NOT NULL,
                        check_name VARCHAR(255) NOT NULL,
                        refused BOOLEAN NOT NULL DEFAULT FALSE,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    CREATE INDEX IF NOT EXISTS idx_detection_replay_attempts_incident
                        ON detection_replay_attempts(org_id, incident_id, created_at DESC);
                """,
                "detection_access_alerts": """
                    CREATE TABLE IF NOT EXISTS detection_access_alerts (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        org_id VARCHAR(255) NOT NULL,
                        provider VARCHAR(32) NOT NULL,
                        detail TEXT,
                        delivered BOOLEAN NOT NULL DEFAULT FALSE,
                        alerted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        resolved_at TIMESTAMPTZ
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_detection_access_alerts_open
                        ON detection_access_alerts(org_id, provider) WHERE resolved_at IS NULL;
                """,
                # Runs worth reading later: failures, errors and changes of status.
                # A passing run that follows a passing run only moves the counters
                # on detection_checks.
                # A standing question Aurora asks again on a schedule by investigating
                # (services/detection/questions.py). Unlike a check it has no command and
                # no number: its answer is ok, problem or unknown, in a few sentences.
                # problem_since is what makes Aurora speak once per problem: it is set by
                # the first "problem" answer and cleared by the next "ok".
                "detection_questions": """
                    CREATE TABLE IF NOT EXISTS detection_questions (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        org_id VARCHAR(255) NOT NULL,
                        created_by VARCHAR(255) NOT NULL,
                        title TEXT NOT NULL,
                        question TEXT NOT NULL,
                        priority VARCHAR(16),
                        interval_seconds INTEGER NOT NULL DEFAULT 86400,
                        state VARCHAR(16) NOT NULL DEFAULT 'live',
                        origin JSONB NOT NULL DEFAULT '{}'::jsonb,
                        last_status VARCHAR(16),
                        last_answer TEXT,
                        last_evidence TEXT,
                        last_run_at TIMESTAMPTZ,
                        last_session_id VARCHAR(255),
                        run_count INTEGER NOT NULL DEFAULT 0,
                        problem_since TIMESTAMPTZ,
                        incident_id UUID,
                        running_session_id VARCHAR(255),
                        running_since TIMESTAMPTZ,
                        retired_by VARCHAR(255),
                        retired_reason TEXT,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_detection_questions_live_title
                        ON detection_questions(org_id, lower(title)) WHERE state = 'live';
                    CREATE INDEX IF NOT EXISTS idx_detection_questions_org
                        ON detection_questions(org_id, state);
                """,
                "detection_question_runs": """
                    CREATE TABLE IF NOT EXISTS detection_question_runs (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        question_id UUID NOT NULL REFERENCES detection_questions(id) ON DELETE CASCADE,
                        org_id VARCHAR(255) NOT NULL,
                        session_id VARCHAR(255),
                        status VARCHAR(16) NOT NULL,
                        answer TEXT,
                        evidence TEXT,
                        incident_id UUID,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    CREATE INDEX IF NOT EXISTS idx_detection_question_runs_question
                        ON detection_question_runs(question_id, created_at DESC);
                """,
                "detection_check_runs": """
                    CREATE TABLE IF NOT EXISTS detection_check_runs (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        check_id UUID NOT NULL REFERENCES detection_checks(id) ON DELETE CASCADE,
                        org_id VARCHAR(255) NOT NULL,
                        revision INTEGER NOT NULL,
                        status VARCHAR(16) NOT NULL,
                        observed TEXT,
                        detail TEXT,
                        duration_ms INTEGER,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    CREATE INDEX IF NOT EXISTS idx_detection_check_runs_check
                        ON detection_check_runs(check_id, created_at DESC);
                """,
                # Right-sizing recommendations proposed by the hpa_vpa_rightsizing action.
                # One live row per (org, workload) while a PR is open; dismissal starts a
                # cooldown so the action does not re-propose a change a human rejected.
                #
                # status values (VARCHAR + documented set, not an ENUM -- there are zero
                # ENUMs in this module and ALTER TYPE ADD VALUE is transaction-hostile):
                #   proposed   -- card posted, PR open (at most one per workload)
                #   dismissed  -- human clicked Dismiss; cooldown_until is running
                #   merged     -- human merged the PR; accepted, NO cooldown
                #   closed     -- closed on the VCS by hand, no cooldown
                #   superseded -- mis-size materially worsened, or a newer rec took over
                "hpa_vpa_recommendations": """
                    CREATE TABLE IF NOT EXISTS hpa_vpa_recommendations (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        org_id VARCHAR(255) NOT NULL,
                        user_id VARCHAR(255) NOT NULL,
                        workload_key VARCHAR(512) NOT NULL,
                        workload VARCHAR(255) NOT NULL,
                        environment VARCHAR(128),
                        service VARCHAR(255),
                        autoscaler VARCHAR(64),
                        metrics_source VARCHAR(32),
                        vcs_provider VARCHAR(32) NOT NULL DEFAULT 'github',
                        repo_full_name VARCHAR(512),
                        pr_number INTEGER,
                        pr_url TEXT,
                        status VARCHAR(32) NOT NULL DEFAULT 'proposed',
                        recommendation JSONB NOT NULL DEFAULT '{}'::jsonb,
                        severity_score NUMERIC,
                        slack_channel_id VARCHAR(64),
                        slack_message_ts VARCHAR(64),
                        action_run_id UUID,
                        dismissed_by VARCHAR(255),
                        -- TIMESTAMPTZ, not TIMESTAMP: these are written as
                        -- aware UTC from Python but compared against NOW() in
                        -- SQL. A naive column discards the offset on write, so
                        -- on any session whose TimeZone is not UTC the 30-day
                        -- cooldown silently drifts by the offset -- long enough
                        -- to re-nag a workload a human dismissed, or to suppress
                        -- one for too long.
                        dismissed_at TIMESTAMPTZ,
                        cooldown_until TIMESTAMPTZ,
                        created_at TIMESTAMPTZ DEFAULT NOW(),
                        updated_at TIMESTAMPTZ DEFAULT NOW()
                    );

                    -- Legacy naive columns are converted by a separate, guarded
                    -- migration below (see "hpa_vpa_recommendations timestamp
                    -- migration"): an unconditional ALTER COLUMN TYPE here would
                    -- re-run every boot and, on a session whose TimeZone is not
                    -- UTC, shift every stored cooldown by the offset each time.

                    CREATE INDEX IF NOT EXISTS idx_hpa_vpa_recs_org_workload
                        ON hpa_vpa_recommendations(org_id, workload_key, created_at DESC);
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_hpa_vpa_recs_live
                        ON hpa_vpa_recommendations(org_id, workload_key) WHERE status = 'proposed';
                    CREATE INDEX IF NOT EXISTS idx_hpa_vpa_recs_cooldown
                        ON hpa_vpa_recommendations(org_id, workload_key, cooldown_until)
                        WHERE cooldown_until IS NOT NULL;
                    -- Superseded by idx_hpa_vpa_recs_live_pr below. Its predicate
                    -- covered every status, so a re-proposal pointing at a PR that
                    -- an earlier dismissal failed to close (a tolerated degraded
                    -- path) hit a unique violation and lost the whole card post.
                    -- CREATE ... IF NOT EXISTS cannot redefine an existing index,
                    -- hence the explicit drop; it is a no-op after the first boot.
                    DROP INDEX IF EXISTS idx_hpa_vpa_recs_pr;
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_hpa_vpa_recs_live_pr
                        ON hpa_vpa_recommendations(org_id, repo_full_name, pr_number)
                        WHERE pr_number IS NOT NULL AND status = 'proposed';
                """,
            }

            # List of tables that should have RLS enabled and a policy applied.
            rls_tables = [
                "cloud_billing_usage",
                "user_tokens",
                "user_connections",
                "provider_metrics",
                "k8s_services",
                "k8s_pods",
                "k8s_nodes",
                "k8s_node_conditions",
                "k8s_deployments",
                "k8s_ingresses",
                "k8s_pod_metrics",
                "k8s_node_metrics",
                "deployments",
                "chat_sessions",
                "user_preferences",
                "deployment_tasks",
                "llm_usage_tracking",
                "rca_notification_emails",
                "kubectl_agent_tokens",
                "mcp_tokens",
                "mcp_token_calls",
                "mcp_user_credentials",
                "kubeconfig_clusters",
                "user_manual_vms",
            ]

            # Tables with org_id NOT in this list (intentional):
            # - users: queried during login before org context is set; RLS would break auth
            # - audit_log: written via record_audit_event() which passes org_id explicitly;
            #   RLS would silently drop inserts when session org_id doesn't match or isn't set
            # - org_invitations: queried during invite/join flows before org context is set
            # - knowledge_base_documents, knowledge_base_memory: cleanup_stale_documents
            #   Celery task runs cross-org sweeps with no user context; needs SECURITY
            #   DEFINER function or BYPASSRLS role before RLS can be added
            rls_tables.append("workspaces")
            rls_tables.append("github_repo_exclusions")
            rls_tables.append("rca_routing_runs")
            rls_tables.append("aurora_deployments")
            rls_tables.append("cloud_feed_metadata")
            rls_tables.append("cloud_ingestion_state")
            rls_tables.append("newrelic_events")
            rls_tables.append("sentry_events")
            rls_tables.append("pagerduty_events")
            rls_tables.append("servicenow_events")

            # Add monitoring tables
            rls_tables.append("cloudwatch_alarms")
            rls_tables.append("grafana_alerts")
            rls_tables.append("datadog_events")
            rls_tables.append("netdata_alerts")
            rls_tables.append("splunk_alerts")
            rls_tables.append("elastic_alerts")
            rls_tables.append("incidentio_alerts")
            rls_tables.append("bigpanda_events")
            rls_tables.append("jenkins_deployment_events")
            rls_tables.append("spinnaker_deployment_events")
            rls_tables.append("dynatrace_problems")
            rls_tables.append("webhook_alert_events")
            rls_tables.append("opsgenie_events")

            # Add incidents table
            # Note: incident_suggestions and incident_thoughts are child tables with CASCADE DELETE
            # so they don't need RLS - incident_alerts is protected separately for safety
            rls_tables.append("incidents")
            rls_tables.append("incident_alerts")
            rls_tables.append("postmortems")
            rls_tables.append("postmortem_exports")
            rls_tables.append("incident_lifecycle_events")
            rls_tables.append("connected_repos")
            rls_tables.append("slack_channels")
            rls_tables.append("execution_steps")
            rls_tables.append("org_command_policies")
            rls_tables.append("org_tool_permissions")
            rls_tables.append("org_connector_access")
            rls_tables.append("org_teams")
            rls_tables.append("org_team_members")
            rls_tables.append("org_team_grants")
            rls_tables.append("rca_findings")
            rls_tables.append("actions")
            rls_tables.append("action_runs")
            rls_tables.append("monitor_checks")
            rls_tables.append("auto_monitors")
            rls_tables.append("postmortem_versions")
            rls_tables.append("artifacts")
            rls_tables.append("artifact_versions")
            rls_tables.append("user_memories")
            rls_tables.append("hpa_vpa_recommendations")
            rls_tables.append("recurrence_verdicts")
            rls_tables.append("detection_checks")
            rls_tables.append("detection_check_revisions")
            rls_tables.append("detection_check_runs")
            rls_tables.append("detection_check_fires")
            rls_tables.append("detection_access_alerts")
            rls_tables.append("detection_chat_signals")
            rls_tables.append("detection_chat_cursors")
            rls_tables.append("detection_chat_reads")
            rls_tables.append("detection_replay_attempts")
            rls_tables.append("laptop_installs")
            rls_tables.append("laptop_deliveries")
            rls_tables.append("laptop_finding_routes")
            rls_tables.append("detection_questions")
            rls_tables.append("detection_question_runs")
            rls_tables.append("sqlserver_queries")


            # Migration: columns added to the detection tables after they first
            # shipped. On a new install the tables do not exist yet and CREATE
            # TABLE includes these columns.
            try:
                cursor.execute("""
                    ALTER TABLE detection_check_fires
                    ADD COLUMN IF NOT EXISTS case_claimed_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS by_hand BOOLEAN NOT NULL DEFAULT FALSE;
                    ALTER TABLE detection_chat_cursors
                    ADD COLUMN IF NOT EXISTS noted_ts VARCHAR(64);
                    ALTER TABLE detection_access_alerts
                    ADD COLUMN IF NOT EXISTS delivered BOOLEAN NOT NULL DEFAULT FALSE;
                    ALTER TABLE detection_checks
                    ADD COLUMN IF NOT EXISTS error_streak INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS review_due_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS review_reason TEXT,
                    ADD COLUMN IF NOT EXISTS review_attempts INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS vouched_by VARCHAR(255);
                """)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding columns to detection tables: {e}")
                conn.rollback()

            # Migration: "worth a look" posts on detection fires. The table may not
            # exist yet (new install); CREATE TABLE includes the columns.
            try:
                cursor.execute("""
                    ALTER TABLE detection_check_fires
                    ADD COLUMN IF NOT EXISTS nudged_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS nudge_channel VARCHAR(64),
                    ADD COLUMN IF NOT EXISTS nudge_ts VARCHAR(64),
                    ADD COLUMN IF NOT EXISTS nudge_clear_noted BOOLEAN NOT NULL DEFAULT FALSE,
                    ADD COLUMN IF NOT EXISTS nudge_clear_attempts INTEGER NOT NULL DEFAULT 0;
                """)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding nudge columns to detection_check_fires: {e}")
                conn.rollback()

            # Migration: windowed checks and replay (services/detection/window.py,
            # replay.py). Same note: on a new install CREATE TABLE has these.
            try:
                cursor.execute("""
                    ALTER TABLE detection_checks
                    ADD COLUMN IF NOT EXISTS window_seconds INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS lag_seconds INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS paused_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS paused_reason TEXT;
                    ALTER TABLE detection_check_revisions
                    ADD COLUMN IF NOT EXISTS replay JSONB;
                    ALTER TABLE detection_check_fires
                    ADD COLUMN IF NOT EXISTS replayed BOOLEAN NOT NULL DEFAULT FALSE;
                """)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding replay columns to detection tables: {e}")
                conn.rollback()

            # Migration: what the Monitoring page says about a check in plain
            # words (services/detection/describe.py), who deleted one, and which
            # scan run wrote, fixed or removed it (the page's Refresh shows what
            # a run changed). Same note: on a new install CREATE TABLE has these.
            try:
                cursor.execute("""
                    ALTER TABLE detection_checks
                    ADD COLUMN IF NOT EXISTS title TEXT,
                    ADD COLUMN IF NOT EXISTS unit VARCHAR(16),
                    ADD COLUMN IF NOT EXISTS priority VARCHAR(16),
                    ADD COLUMN IF NOT EXISTS priority_set_by VARCHAR(255),
                    ADD COLUMN IF NOT EXISTS describe_attempts INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS retired_by VARCHAR(255),
                    ADD COLUMN IF NOT EXISTS retired_run_id UUID,
                    ADD COLUMN IF NOT EXISTS removal_suggested TEXT,
                    ADD COLUMN IF NOT EXISTS removal_suggested_run_id UUID;
                    ALTER TABLE detection_check_revisions
                    ADD COLUMN IF NOT EXISTS action_run_id UUID;
                """)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding description columns to detection_checks: {e}")
                conn.rollback()

            # Migration: the chat tables as they are now (services/detection/
            # chat_signals.py), for a database that ran an earlier shape of them.
            # CREATE TABLE below then finds the columns its indexes name.
            try:
                cursor.execute("""
                    ALTER TABLE detection_chat_signals
                    ADD COLUMN IF NOT EXISTS message_count INTEGER NOT NULL DEFAULT 1,
                    ADD COLUMN IF NOT EXISTS status VARCHAR(16) NOT NULL DEFAULT 'new',
                    ADD COLUMN IF NOT EXISTS status_detail TEXT,
                    ADD COLUMN IF NOT EXISTS severity VARCHAR(16),
                    ADD COLUMN IF NOT EXISTS merged_into UUID,
                    ADD COLUMN IF NOT EXISTS session_id VARCHAR(64),
                    ADD COLUMN IF NOT EXISTS confirmed_by VARCHAR(255),
                    ADD COLUMN IF NOT EXISTS verify_started_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    ADD COLUMN IF NOT EXISTS thread_ts VARCHAR(64),
                    ADD COLUMN IF NOT EXISTS kind VARCHAR(16) NOT NULL DEFAULT 'problem',
                    ADD COLUMN IF NOT EXISTS reply TEXT,
                    ADD COLUMN IF NOT EXISTS reply_ts VARCHAR(64),
                    ADD COLUMN IF NOT EXISTS replied_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS pointed_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS related_to UUID,
                    ADD COLUMN IF NOT EXISTS reply_checks INTEGER NOT NULL DEFAULT 0;
                    ALTER TABLE detection_chat_cursors
                    ALTER COLUMN last_ts DROP NOT NULL,
                    ALTER COLUMN updated_at DROP NOT NULL,
                    ALTER COLUMN updated_at DROP DEFAULT,
                    ADD COLUMN IF NOT EXISTS level VARCHAR(8),
                    ADD COLUMN IF NOT EXISTS pending_since TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS failed_attempts INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS threads JSONB NOT NULL DEFAULT '{}'::jsonb;
                """)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error updating the detection chat tables: {e}")
                conn.rollback()

            # Migration: Add rca_celery_task_id column to incidents table if it doesn't exist
            try:
                cursor.execute("""
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS rca_celery_task_id VARCHAR(255);
                """)
                conn.commit()
                logging.info(
                    "Added rca_celery_task_id column to incidents table (if not exists)."
                )
            except Exception as e:
                logging.warning(f"Error adding rca_celery_task_id column to incidents: {e}")
                conn.rollback()

            # Migration: an RCA stopped before it finished (time limit, stall, error)
            # keeps why, so it can be continued; how often it was continued; and
            # which task is running the RCA itself, as opposed to a follow-up chat.
            try:
                cursor.execute("""
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS rca_unfinished_reason VARCHAR(20),
                    ADD COLUMN IF NOT EXISTS rca_continuations INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS rca_run_task_id VARCHAR(255);
                """)
                conn.commit()
            except Exception as e:
                # Table may not exist yet (new install); CREATE TABLE includes the columns.
                logging.warning(f"Error adding RCA continuation columns to incidents: {e}")
                conn.rollback()

            # Migration: alert RCAs over the org's budget wait on the incident
            # (aurora_status 'queued') instead of being dropped; see
            # chat/background/rca_dispatch.py.
            try:
                cursor.execute("""
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS rca_dispatched_at TIMESTAMP,
                    ADD COLUMN IF NOT EXISTS rca_queue_reason VARCHAR(20),
                    ADD COLUMN IF NOT EXISTS rca_queued_at TIMESTAMP,
                    ADD COLUMN IF NOT EXISTS rca_queued_request JSONB,
                    ADD COLUMN IF NOT EXISTS rca_start_attempts INTEGER NOT NULL DEFAULT 0;
                """)
                conn.commit()
            except Exception as e:
                # Table may not exist yet (new install); CREATE TABLE includes the columns.
                logging.warning(f"Error adding RCA queue columns to incidents: {e}")
                conn.rollback()

            # Migration: Add merged_into_incident_id column to incidents table if it exists
            # This must run BEFORE table creation scripts because the incidents creation
            # script includes a CREATE INDEX on this column, which fails if the table
            # exists but the column doesn't.
            try:
                cursor.execute("""
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS merged_into_incident_id UUID REFERENCES incidents(id) ON DELETE SET NULL;
                """)
                conn.commit()
                logging.info(
                    "Ensured merged_into_incident_id column exists on incidents table."
                )
            except Exception as e:
                # Table may not exist yet (new install) - that's fine,
                # CREATE TABLE will include the column.
                logging.warning(f"Error adding merged_into_incident_id column to incidents: {e}")
                conn.rollback()

            # Migration: Rename github_connected_repos → connected_repos BEFORE table creation
            # (must run first so CREATE TABLE IF NOT EXISTS doesn't create an empty duplicate)
            try:
                cursor.execute("""
                    DO $$
                    BEGIN
                        IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'github_connected_repos')
                           AND NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'connected_repos') THEN
                            ALTER TABLE github_connected_repos RENAME TO connected_repos;
                        END IF;
                    END $$;
                """)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error renaming github_connected_repos to connected_repos: {e}")
                conn.rollback()

            # Migration: bring renamed table to provider-aware schema
            try:
                cursor.execute("""
                    DO $$
                    BEGIN
                        -- Add provider column if missing (old github_connected_repos didn't have it)
                        IF NOT EXISTS (
                            SELECT 1 FROM information_schema.columns
                            WHERE table_name = 'connected_repos' AND column_name = 'provider'
                        ) THEN
                            ALTER TABLE connected_repos
                                ADD COLUMN provider VARCHAR(20) NOT NULL DEFAULT 'github';
                        END IF;

                        -- Drop old unique constraint (user_id, repo_full_name) and create new one
                        IF NOT EXISTS (
                            SELECT 1 FROM pg_constraint
                            WHERE conname = 'connected_repos_user_id_provider_repo_full_name_key'
                        ) THEN
                            -- Drop any legacy unique constraint on (user_id, repo_full_name)
                            BEGIN
                                ALTER TABLE connected_repos
                                    DROP CONSTRAINT IF EXISTS github_connected_repos_user_id_repo_full_name_key;
                            EXCEPTION WHEN undefined_object THEN NULL;
                            END;
                            ALTER TABLE connected_repos
                                ADD CONSTRAINT connected_repos_user_id_provider_repo_full_name_key
                                UNIQUE (user_id, provider, repo_full_name);
                        END IF;
                    END $$;
                """)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error completing connected_repos schema migration: {e}")
                conn.rollback()

            # Execute table creation scripts
            for table_name, create_script in create_tables.items():
                cursor.execute(create_script)
                logging.info(f"Table '{table_name}' initialized successfully.")
            # Committed first, so a rollback in the warn-and-rollback block below
            # cannot undo the tables just created.
            conn.commit()

            # RCA queue columns and their indexes, once the incidents table exists.
            # The columns are added again here because the pre-creation migration
            # above may have rolled back (e.g. a lock timeout on a busy table);
            # the indexes are built only after the columns are known to exist.
            try:
                cursor.execute("""
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS rca_dispatched_at TIMESTAMP,
                    ADD COLUMN IF NOT EXISTS rca_queue_reason VARCHAR(20),
                    ADD COLUMN IF NOT EXISTS rca_queued_at TIMESTAMP,
                    ADD COLUMN IF NOT EXISTS rca_queued_request JSONB,
                    ADD COLUMN IF NOT EXISTS rca_start_attempts INTEGER NOT NULL DEFAULT 0;
                    CREATE INDEX IF NOT EXISTS idx_incidents_rca_queue
                        ON incidents(org_id, rca_queued_at) WHERE aurora_status = 'queued';
                    CREATE INDEX IF NOT EXISTS idx_incidents_rca_dispatched
                        ON incidents(org_id, rca_dispatched_at) WHERE rca_dispatched_at IS NOT NULL;
                """)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error completing RCA queue columns on incidents: {e}")
                conn.rollback()

            # Existing installs predate team_id. The CREATE above includes it,
            # so this only rewrites the primary key on a table that already existed.
            try:
                cursor.execute(
                    "ALTER TABLE org_connector_access "
                    "ADD COLUMN IF NOT EXISTS team_id VARCHAR(255) NOT NULL DEFAULT '';"
                )
                cursor.execute(
                    """SELECT pg_get_constraintdef(oid) FROM pg_constraint
                        WHERE conrelid = 'org_connector_access'::regclass AND contype = 'p'"""
                )
                primary = cursor.fetchone()
                # Old primary key has no team, so two audiences could not store the same role
                if primary and "team_id" not in primary[0]:
                    cursor.execute(
                        "ALTER TABLE org_connector_access DROP CONSTRAINT org_connector_access_pkey"
                    )
                    cursor.execute(
                        """ALTER TABLE org_connector_access
                           ADD PRIMARY KEY (org_id, team_id, connector, scope_id, credential, role)"""
                    )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error ensuring team_id on org_connector_access: {e}")
                conn.rollback()

            # Migration: netdata_alerts.alert_name was VARCHAR(255), and an alert
            # with a longer name failed its insert and was lost. Guarded on the
            # current type so a converted table is not locked again on every boot.
            try:
                cursor.execute("""
                    DO $$
                    BEGIN
                        IF EXISTS (
                            SELECT 1 FROM information_schema.columns
                             WHERE table_schema = current_schema()
                               AND table_name = 'netdata_alerts'
                               AND column_name = 'alert_name'
                               AND data_type = 'character varying'
                        ) THEN
                            ALTER TABLE netdata_alerts ALTER COLUMN alert_name TYPE TEXT;
                        END IF;
                    END $$;
                """)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error widening netdata_alerts.alert_name to TEXT: {e}")
                conn.rollback()

            # Migration: hpa_vpa_recommendations timestamp migration. The table
            # shipped with naive TIMESTAMPs but Python writes aware UTC and SQL
            # compares against NOW(), so a naive column drifts the 30-day cooldown
            # by the session offset. Guarded on the current column type: an
            # unconditional ALTER ... TYPE TIMESTAMPTZ USING x AT TIME ZONE 'UTC'
            # is NOT idempotent -- re-running it on an already-converted column
            # re-interprets the local rendering as UTC and shifts every stored
            # cooldown by the offset on every boot.
            try:
                cursor.execute("""
                    DO $$
                    DECLARE col text;
                    BEGIN
                        FOR col IN
                            SELECT column_name FROM information_schema.columns
                             WHERE table_schema = current_schema()
                               AND table_name = 'hpa_vpa_recommendations'
                               AND column_name IN ('dismissed_at', 'cooldown_until',
                                                   'created_at', 'updated_at')
                               AND data_type = 'timestamp without time zone'
                        LOOP
                            EXECUTE format(
                                'ALTER TABLE hpa_vpa_recommendations '
                                'ALTER COLUMN %I TYPE TIMESTAMPTZ '
                                'USING %I AT TIME ZONE ''UTC''', col, col);
                        END LOOP;
                    END $$;
                """)
                conn.commit()
            except Exception as e:
                logging.warning(
                    f"Error converting hpa_vpa_recommendations timestamps to TIMESTAMPTZ: {e}"
                )
                conn.rollback()

            try:
                cursor.execute(
                    "ALTER TABLE connected_repos ADD COLUMN IF NOT EXISTS installation_id BIGINT NULL;"
                )
                cursor.execute(
                    """UPDATE connected_repos r
                          SET installation_id = NULL
                        WHERE installation_id IS NOT NULL
                          AND NOT EXISTS (
                              SELECT 1 FROM github_installations i
                               WHERE i.installation_id = r.installation_id
                          );"""
                )
                cursor.execute(
                    """DO $$
                       BEGIN
                           IF NOT EXISTS (
                               SELECT 1 FROM pg_constraint
                                WHERE conname = 'connected_repos_installation_id_fkey'
                           ) THEN
                               ALTER TABLE connected_repos
                                   ADD CONSTRAINT connected_repos_installation_id_fkey
                                   FOREIGN KEY (installation_id)
                                   REFERENCES github_installations(installation_id)
                                   ON DELETE SET NULL;
                           END IF;
                       END $$;"""
                )
                conn.commit()
                logging.info(
                    "Ensured installation_id column + FK exist on connected_repos table."
                )
            except Exception as e:
                logging.warning(
                    f"Error adding installation_id column/FK to connected_repos: {e}"
                )
                conn.rollback()

            # Migration: record which repo a webhook came from and what change
            # gating did with it, so a PR without a review can be explained.
            try:
                cursor.execute(
                    """ALTER TABLE webhook_deliveries
                       ADD COLUMN IF NOT EXISTS repo_full_name VARCHAR(255) NULL,
                       ADD COLUMN IF NOT EXISTS gating_outcome VARCHAR(32) NULL;"""
                )
                conn.commit()
                logging.info("Ensured gating outcome columns exist on webhook_deliveries table.")
            except Exception as e:
                logging.warning(f"Error adding gating outcome columns to webhook_deliveries: {e}")
                conn.rollback()

            # Migration: remember when an installation's first full repo
            # import landed, so later automatic imports only add repos created
            # after it (github_repo_exclusions covers removals). Links that
            # exist when the column is added count as imported: the backfill
            # repairs specific installations by id instead of guessing.
            try:
                cursor.execute(
                    """SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'user_github_installations'
                          AND column_name = 'repos_imported_at'"""
                )
                had_marker = cursor.fetchone() is not None
                cursor.execute(
                    """ALTER TABLE user_github_installations
                       ADD COLUMN IF NOT EXISTS disconnected_at TIMESTAMP NULL,
                       ADD COLUMN IF NOT EXISTS repos_imported_at TIMESTAMP NULL,
                       ADD COLUMN IF NOT EXISTS repos_import_legacy BOOLEAN NOT NULL DEFAULT FALSE;"""
                )
                if not had_marker:
                    # Legacy: removals before this deploy were never recorded,
                    # so the sync only adds repos created after the marker.
                    cursor.execute(
                        """UPDATE user_github_installations
                              SET repos_imported_at = COALESCE(linked_at, NOW() AT TIME ZONE 'UTC'),
                                  repos_import_legacy = TRUE
                            WHERE disconnected_at IS NULL"""
                    )
                conn.commit()
                logging.info("Ensured GitHub repo import marker exists.")
            except Exception as e:
                logging.warning(f"Error adding GitHub repo import marker: {e}")
                conn.rollback()

            # Migration: Add change_gating_enabled to connected_repos so
            # existing deployments can enroll repos in PR change gating.
            try:
                cursor.execute(
                    "ALTER TABLE connected_repos ADD COLUMN IF NOT EXISTS change_gating_enabled BOOLEAN DEFAULT FALSE;"
                )
                conn.commit()
                logging.info(
                    "Ensured change_gating_enabled column exists on connected_repos table."
                )
            except Exception as e:
                logging.warning(
                    f"Error adding change_gating_enabled column to connected_repos: {e}"
                )
                conn.rollback()

            # NOTE: The slack_channels.is_dismissed column is now unused —
            # channel membership is the single source of truth (a channel is
            # Active iff Aurora is a member of it), so the old "dismiss without
            # leaving" flag no longer exists. We intentionally do NOT drop it here
            # yet: dropping a column at startup breaks any still-running pods from
            # the previous release during a rolling deploy (their INSERT/SELECT of
            # is_dismissed would error until the rollout completes). Leaving the
            # column in place is harmless (nothing reads or writes it). Drop it in
            # a follow-up release once all pods are on this version.

            # Migration: Bitbucket Incident Prevention (DEV-1439).
            # - webhook_hook_uuid: the Bitbucket repo hook UUID (when Aurora
            #   managed to create the hook via API) so disable/disconnect can
            #   delete it.
            # - organizations.bitbucket_webhook_secret_ref: secrets-backend
            #   reference for the org's webhook HMAC secret (one secret shared
            #   by every repo hook in the org).
            # - webhook_verified_at: when a delivery for this repo last passed
            #   HMAC validation. Proof the hook is live that needs no API
            #   scopes, unlike webhook_hook_uuid which only exists when Aurora
            #   created the hook itself (requires repo admin).
            # - webhook_verified_url: the delivery URL that verification was
            #   for. When Aurora's public URL changes the old hook is dead, so
            #   comparing against it turns a stale hook into a visible error
            #   instead of a green badge that silently never fires.
            try:
                cursor.execute(
                    "ALTER TABLE connected_repos ADD COLUMN IF NOT EXISTS webhook_hook_uuid VARCHAR(64);"
                )
                cursor.execute(
                    "ALTER TABLE connected_repos ADD COLUMN IF NOT EXISTS webhook_verified_at TIMESTAMPTZ;"
                )
                cursor.execute(
                    "ALTER TABLE connected_repos ADD COLUMN IF NOT EXISTS webhook_verified_url TEXT;"
                )
                cursor.execute(
                    "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS bitbucket_webhook_secret_ref TEXT;"
                )
                conn.commit()
                logging.info(
                    "Ensured Bitbucket Incident Prevention columns exist "
                    "(connected_repos.webhook_hook_uuid, connected_repos.webhook_verified_at, "
                    "connected_repos.webhook_verified_url, "
                    "organizations.bitbucket_webhook_secret_ref)."
                )
            except Exception as e:
                logging.warning(
                    f"Error adding Bitbucket Incident Prevention columns: {e}"
                )
                conn.rollback()

            # Migration: Add disconnected_at to user_github_installations so
            # Aurora-side disconnect can soft-delete the link instead of
            # dropping the row. Reconnects (which often don't re-fire GitHub's
            # install callback when the App is already installed) just clear
            # this column instead of relying on a fresh installation_id.
            try:
                cursor.execute(
                    "ALTER TABLE user_github_installations ADD COLUMN IF NOT EXISTS disconnected_at TIMESTAMP NULL;"
                )
                cursor.execute(
                    """CREATE INDEX IF NOT EXISTS idx_user_github_installations_installation_id
                       ON user_github_installations(installation_id)
                       WHERE disconnected_at IS NULL;"""
                )
                conn.commit()
                logging.info(
                    "Ensured disconnected_at column + partial index exist on user_github_installations table."
                )
            except Exception as e:
                logging.warning(
                    f"Error adding disconnected_at column/index to user_github_installations: {e}"
                )
                conn.rollback()

            # Ask mode can honor a customer allow rule. Existing rows stay agent-only.
            try:
                cursor.execute(
                    "ALTER TABLE org_command_policies "
                    "ADD COLUMN IF NOT EXISTS scope VARCHAR(20) NOT NULL DEFAULT 'agent';"
                )
                conn.commit()
                logging.info("Ensured scope column exists on org_command_policies.")
            except Exception as e:
                conn.rollback()
                logging.warning(f"Migration for org_command_policies.scope: {e}")

            # Migration: add system action columns to actions table
            try:
                cursor.execute("ALTER TABLE actions ADD COLUMN IF NOT EXISTS is_system BOOLEAN NOT NULL DEFAULT false;")
                cursor.execute("ALTER TABLE actions ADD COLUMN IF NOT EXISTS system_key VARCHAR(100);")
                cursor.execute("ALTER TABLE actions ADD COLUMN IF NOT EXISTS default_instructions TEXT;")
                cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_actions_system_key ON actions(org_id, system_key) WHERE system_key IS NOT NULL;")
                conn.commit()
                logging.info("Ensured system action columns exist on actions table.")
            except Exception as e:
                conn.rollback()
                logging.warning(f"Migration for actions system columns: {e}")

            # Migration: add plan_tier to organizations.
            # Inert in OSS — defaults to 'free' and is only enforced when a
            # deployment activates a paywall (see AURORA_HOOKS_MODULE / the
            # before_add_member hook). Plain OSS never enforces on this column.
            try:
                cursor.execute(
                    "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS plan_tier VARCHAR(20) DEFAULT 'free';"
                )
                conn.commit()
                logging.info("Ensured plan_tier column exists on organizations table.")
            except Exception as e:
                conn.rollback()
                logging.warning(f"Migration for organizations.plan_tier: {e}")

            # Migration: the starting value of the alert_most_likely_person switch, on for every
            # organization. What an admin chose is a saved preference, which is_on() reads first.
            # The update is for a database that got the column when it still started as off.
            try:
                cursor.execute("ALTER TABLE organizations ADD COLUMN IF NOT EXISTS alerts_people BOOLEAN DEFAULT TRUE;")
                cursor.execute("ALTER TABLE organizations ALTER COLUMN alerts_people SET DEFAULT TRUE;")
                cursor.execute("UPDATE organizations SET alerts_people = TRUE WHERE alerts_people IS NOT TRUE;")
                conn.commit()
            except Exception as e:
                conn.rollback()
                logging.warning(f"Migration for organizations.alerts_people: {e}")

            # Migration: ensure incident_alerts.user_id exists and is backfilled
            try:
                cursor.execute(
                    "ALTER TABLE incident_alerts ADD COLUMN IF NOT EXISTS user_id VARCHAR(1000);"
                )
                cursor.execute(
                    "ALTER TABLE incident_alerts ADD COLUMN IF NOT EXISTS received_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP;"
                )
                cursor.execute(
                    """
                    UPDATE incident_alerts ia
                    SET user_id = i.user_id
                    FROM incidents i
                    WHERE ia.incident_id = i.id
                      AND ia.user_id IS NULL;
                    """
                )
                cursor.execute(
                    "ALTER TABLE incident_alerts ALTER COLUMN user_id SET NOT NULL;"
                )
                conn.commit()
                logging.info(
                    "Ensured user_id column exists and is populated on incident_alerts table."
                )
            except Exception as e:
                logging.warning(f"Error ensuring user_id on incident_alerts table: {e}")
                conn.rollback()

            # Add read_only_role_arn to user_connections table for single source of truth
            try:
                cursor.execute(
                    "ALTER TABLE user_connections ADD COLUMN IF NOT EXISTS read_only_role_arn VARCHAR(512);"
                )
                conn.commit()
                logging.info(
                    "Ensured read_only_role_arn column exists on user_connections table."
                )
            except Exception as e:
                logging.warning(
                    f"Error ensuring read_only_role_arn column in user_connections: {e}"
                )
                conn.rollback()

            # Add region column to user_connections for multi-account support
            try:
                cursor.execute(
                    "ALTER TABLE user_connections ADD COLUMN IF NOT EXISTS region VARCHAR(50);"
                )
                conn.commit()
                logging.info(
                    "Ensured region column exists on user_connections table."
                )
            except Exception as e:
                logging.error(
                    "FATAL: Failed to ensure region column in user_connections: %s", e
                )
                conn.rollback()
                raise

            # Add workspace_id to user_connections so credential refresh can
            # look up the external_id without a fragile JOIN through workspaces.
            try:
                cursor.execute(
                    "ALTER TABLE user_connections ADD COLUMN IF NOT EXISTS workspace_id VARCHAR(255);"
                )
                conn.commit()
                logging.info(
                    "Ensured workspace_id column exists on user_connections table."
                )
            except Exception as e:
                logging.error(
                    "FATAL: Failed to ensure workspace_id column in user_connections: %s", e
                )
                conn.rollback()
                raise

            # Add stateless migration columns to user_tokens if they don't exist
            try:
                cursor.execute("""
                    ALTER TABLE user_tokens 
                    ADD COLUMN IF NOT EXISTS session_data JSONB,
                    ADD COLUMN IF NOT EXISTS last_activity TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT true;
                """)
                logging.info(
                    "Added stateless migration columns to user_tokens table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding stateless columns to user_tokens: {e}")
                conn.rollback()

            # Migration: replace per-user unique constraint with per-org unique constraint on
            # user_tokens so that an org shares one credential row per provider.
            try:
                # Step 1: collect secret_refs of rows that will be removed by deduplication
                # so their Vault entries can be cleaned up before the rows are deleted.
                orphaned_refs = []
                try:
                    cursor.execute("""
                        SELECT secret_ref FROM user_tokens
                        WHERE id IN (
                            SELECT id FROM (
                                SELECT id,
                                       ROW_NUMBER() OVER (
                                           PARTITION BY org_id, provider
                                           ORDER BY COALESCE(last_activity, timestamp) DESC
                                       ) AS rn
                                FROM user_tokens
                            ) ranked
                            WHERE rn > 1
                        ) AND secret_ref IS NOT NULL
                    """)
                    orphaned_refs = [row[0] for row in cursor.fetchall() if row[0]]
                except Exception as e:
                    logging.warning(f"Could not collect orphaned secret_refs before dedup: {e}")

                # Step 2: delete orphaned Vault secrets before removing DB rows
                if orphaned_refs:
                    try:
                        from utils.secrets.secret_ref_utils import SecretRefManager
                        sm = SecretRefManager()
                        for ref in orphaned_refs:
                            try:
                                sm.delete_secret(ref)
                            except Exception as ref_err:
                                logging.warning(f"Failed to delete orphaned Vault secret: {ref_err}")
                        logging.info(
                            "Cleaned up %d orphaned Vault secret(s) before deduplication.",
                            len(orphaned_refs),
                        )
                    except Exception as e:
                        logging.warning(f"Could not clean up orphaned Vault secrets: {e}")

                # Step 3: dedup rows and swap the unique constraint.
                # NULLS NOT DISTINCT (PG ≥ 15) makes (NULL, provider) a unique key, so
                # the dedup runs over ALL rows — not only those with a non-NULL org_id.
                cursor.execute("""
                    DO $$
                    BEGIN
                        DELETE FROM user_tokens
                        WHERE id IN (
                            SELECT id FROM (
                                SELECT id,
                                       ROW_NUMBER() OVER (
                                           PARTITION BY org_id, provider
                                           ORDER BY COALESCE(last_activity, timestamp) DESC
                                       ) AS rn
                                FROM user_tokens
                            ) ranked
                            WHERE rn > 1
                        );

                        -- Drop the old per-user constraint if it still exists
                        IF EXISTS (
                            SELECT 1 FROM pg_constraint
                            WHERE conname = 'user_tokens_user_id_provider_key'
                              AND conrelid = 'user_tokens'::regclass
                        ) THEN
                            ALTER TABLE user_tokens DROP CONSTRAINT user_tokens_user_id_provider_key;
                        END IF;

                        -- Add the new per-org constraint if it doesn't exist yet.
                        -- NULLS NOT DISTINCT ensures (NULL, provider) is also unique.
                        IF NOT EXISTS (
                            SELECT 1 FROM pg_constraint
                            WHERE conname = 'user_tokens_org_id_provider_key'
                              AND conrelid = 'user_tokens'::regclass
                        ) THEN
                            ALTER TABLE user_tokens ADD CONSTRAINT user_tokens_org_id_provider_key
                                UNIQUE NULLS NOT DISTINCT (org_id, provider);
                        END IF;
                    END
                    $$;
                """)
                logging.info("Migrated user_tokens unique constraint to (org_id, provider).")
                conn.commit()
            except Exception as e:
                logging.warning(f"Error migrating user_tokens unique constraint: {e}")
                conn.rollback()

            # Migration: Add ui_state column to chat_sessions if it doesn't exist
            try:
                cursor.execute("""
                    ALTER TABLE chat_sessions 
                    ADD COLUMN IF NOT EXISTS ui_state JSONB DEFAULT '{}'::jsonb;
                """)
                logging.info(
                    "Added ui_state column to chat_sessions table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding ui_state column: {e}")
                conn.rollback()

            # Migration: Add llm_context_history column to chat_sessions if it doesn't exist
            try:
                cursor.execute("""
                    ALTER TABLE chat_sessions 
                    ADD COLUMN IF NOT EXISTS llm_context_history JSONB DEFAULT '[]'::jsonb;
                """)
                logging.info(
                    "Added llm_context_history column to chat_sessions table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding llm_context_history column: {e}")
                conn.rollback()

            # Migration: Add status column to chat_sessions if it doesn't exist
            try:
                cursor.execute("""
                    ALTER TABLE chat_sessions 
                    ADD COLUMN IF NOT EXISTS status VARCHAR(20) DEFAULT 'active';
                """)
                logging.info(
                    "Added status column to chat_sessions table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding status column: {e}")
                conn.rollback()

            # Migration: heartbeat_at is written every 30 seconds by the worker
            # running a background session (chat.background.liveness). NULL means
            # no worker has picked the session up yet.
            try:
                cursor.execute("""
                    ALTER TABLE chat_sessions
                    ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMP NULL;
                """)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding heartbeat_at column: {e}")
                conn.rollback()

            # Migration: Add incident_id column to chat_sessions if it doesn't exist
            try:
                cursor.execute("""
                    ALTER TABLE chat_sessions
                    ADD COLUMN IF NOT EXISTS incident_id UUID;
                """)
                logging.info(
                    "Added incident_id column to chat_sessions table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding incident_id column: {e}")
                conn.rollback()

            # Migration: Add foreign key constraint for incident_id if it doesn't exist
            try:
                cursor.execute("""
                    DO $$ 
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1 FROM pg_constraint 
                            WHERE conname = 'chat_sessions_incident_id_fkey'
                        ) THEN
                            ALTER TABLE chat_sessions 
                            ADD CONSTRAINT chat_sessions_incident_id_fkey 
                            FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE SET NULL;
                        END IF;
                    END $$;
                """)
                logging.info(
                    "Added foreign key constraint for incident_id on chat_sessions table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding incident_id foreign key constraint: {e}")
                conn.rollback()

            # Migration: Add index for incident_id if it doesn't exist
            try:
                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS idx_chat_sessions_incident_id 
                    ON chat_sessions(incident_id);
                """)
                logging.info(
                    "Added index for incident_id on chat_sessions table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding incident_id index: {e}")
                conn.rollback()

            # Migration: Add pending_turn column (live HITL state, separate from
            # the append-only messages history). Cleared by the command gate
            # once the user resolves the confirmation. Rehydrated as a
            # synthetic tail card on session load.
            try:
                cursor.execute("""
                    ALTER TABLE chat_sessions
                    ADD COLUMN IF NOT EXISTS pending_turn JSONB;
                """)
                logging.info(
                    "Added pending_turn column to chat_sessions table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding pending_turn column: {e}")
                conn.rollback()

            # Migration: share_token. Set while the chat is shared by link
            # (/share/<org>/<token>); NULL means not shared.
            try:
                cursor.execute("""
                    ALTER TABLE chat_sessions ADD COLUMN IF NOT EXISTS share_token VARCHAR(64);
                    CREATE UNIQUE INDEX IF NOT EXISTS chat_sessions_share_token
                        ON chat_sessions (share_token) WHERE share_token IS NOT NULL;
                """)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding share_token column: {e}")
                conn.rollback()

            # Migration: started_by_aurora. TRUE when nobody asked for the run
            # (utils/run_identity.py). Existing sessions are filled in when the
            # column is added, in the same transaction: a boot that can't do
            # both does neither and stops, since every new session writes the
            # column. The restart tries again.
            try:
                cursor.execute(
                    """SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'chat_sessions'
                          AND column_name = 'started_by_aurora'"""
                )
                if cursor.fetchone() is None:
                    from utils.run_identity import BACKFILL_SQL
                    cursor.execute("""
                        ALTER TABLE chat_sessions
                        ADD COLUMN IF NOT EXISTS started_by_aurora BOOLEAN NOT NULL DEFAULT FALSE;
                    """)
                    # FORCE RLS would hide every row from the update.
                    backfill_tables = ("chat_sessions", "action_runs", "incidents")
                    for table in backfill_tables:
                        cursor.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
                    cursor.execute(BACKFILL_SQL)
                    logging.info(f"Marked {cursor.rowcount} existing sessions as started by Aurora.")
                    for table in backfill_tables:
                        cursor.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
                conn.commit()
            except Exception as e:
                conn.rollback()
                raise RuntimeError("Required started_by_aurora migration failed") from e

            # Migration: Add security_tainted column. When NeMo's input rail
            # blocks the opening user message in a foreground chat, we mark
            # the session tainted instead of hard-failing; every subsequent
            # tool call then requires user approval via the command gate.
            try:
                cursor.execute("""
                    ALTER TABLE chat_sessions
                    ADD COLUMN IF NOT EXISTS security_tainted BOOLEAN NOT NULL DEFAULT false;
                """)
                logging.info(
                    "Added security_tainted column to chat_sessions table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding security_tainted column: {e}")
                conn.rollback()

            # Migration: Add surcharge fields to llm_usage_tracking table if they don't exist
            try:
                cursor.execute("""
                    ALTER TABLE llm_usage_tracking 
                    ADD COLUMN IF NOT EXISTS surcharge_rate DECIMAL(5,4) DEFAULT 0.0000;
                """)
                cursor.execute("""
                    ALTER TABLE llm_usage_tracking 
                    ADD COLUMN IF NOT EXISTS surcharge_amount DECIMAL(10,6) GENERATED ALWAYS AS (estimated_cost * surcharge_rate) STORED;
                """)
                cursor.execute("""
                    ALTER TABLE llm_usage_tracking 
                    ADD COLUMN IF NOT EXISTS total_cost_with_surcharge DECIMAL(10,6) GENERATED ALWAYS AS (estimated_cost * (1 + surcharge_rate)) STORED;
                """)
                logging.info(
                    "Added surcharge fields to llm_usage_tracking table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(
                    f"Error adding surcharge fields to llm_usage_tracking: {e}"
                )
                conn.rollback()

            # Migration: Add prompt-cache token columns to llm_usage_tracking
            try:
                cursor.execute("""
                    ALTER TABLE llm_usage_tracking
                    ADD COLUMN IF NOT EXISTS cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS cache_write_tokens INTEGER NOT NULL DEFAULT 0;
                """)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding cache token columns to llm_usage_tracking: {e}")
                conn.rollback()

            # Migration: Zero out surcharge_rate (markup removed, raw provider costs only)
            try:
                cursor.execute("""
                    ALTER TABLE llm_usage_tracking
                    ALTER COLUMN surcharge_rate SET DEFAULT 0.0000;
                """)
                cursor.execute("""
                    SELECT EXISTS(
                        SELECT 1 FROM llm_usage_tracking
                        WHERE surcharge_rate != 0.0000
                        LIMIT 1
                    );
                """)
                has_nonzero = cursor.fetchone()[0]
                if has_nonzero:
                    cursor.execute("""
                        UPDATE llm_usage_tracking
                        SET surcharge_rate = 0.0000
                        WHERE surcharge_rate != 0.0000;
                    """)
                    logging.info(f"Zeroed surcharge_rate on {cursor.rowcount} llm_usage_tracking rows.")
                conn.commit()
            except Exception as e:
                logging.warning(f"Error zeroing surcharge_rate: {e}")
                conn.rollback()

            # Migration: Backfill org_id on llm_usage_tracking from users table
            try:
                cursor.execute("""
                    SELECT EXISTS(
                        SELECT 1 FROM llm_usage_tracking
                        WHERE org_id IS NULL
                        LIMIT 1
                    );
                """)
                has_null_org = cursor.fetchone()[0]
                if has_null_org:
                    cursor.execute("""
                        UPDATE llm_usage_tracking lut
                        SET org_id = u.org_id
                        FROM users u
                        WHERE lut.user_id = u.id::text
                          AND lut.org_id IS NULL
                          AND u.org_id IS NOT NULL;
                    """)
                    updated = cursor.rowcount
                    if updated > 0:
                        logging.info(f"Backfilled org_id on {updated} llm_usage_tracking rows.")
                conn.commit()
            except Exception as e:
                logging.warning(f"Error backfilling org_id on llm_usage_tracking: {e}")
                conn.rollback()

            # Migration: Add secret_ref column to user_tokens for Vault integration
            try:
                cursor.execute(
                    """
                    ALTER TABLE user_tokens
                    ADD COLUMN IF NOT EXISTS secret_ref VARCHAR(512);
                    """
                )
                logging.info(
                    "Added secret_ref column to user_tokens table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding secret_ref column to user_tokens: {e}")
                conn.rollback()

            # Migration: Make token_data column nullable for Vault migration
            try:
                cursor.execute(
                    """
                    ALTER TABLE user_tokens
                    ALTER COLUMN token_data DROP NOT NULL;
                    """
                )
                logging.info("Made token_data column nullable in user_tokens table.")
                conn.commit()
            except Exception as e:
                logging.warning(f"Error making token_data nullable: {e}")
                conn.rollback()

            # Migration: Add email column to user_tokens for GCP provider
            try:
                cursor.execute(
                    """
                    ALTER TABLE user_tokens
                    ADD COLUMN IF NOT EXISTS email VARCHAR(255);
                    """
                )
                logging.info("Added email column to user_tokens table (if not exists).")
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding email column to user_tokens: {e}")
                conn.rollback()

            # When the first request passed a webhook alert source's secret
            # check. Until then the connection is waiting, not connected, and
            # rejected_at is when a request last failed that check.
            try:
                cursor.execute(
                    "ALTER TABLE user_tokens "
                    "ADD COLUMN IF NOT EXISTS verified_at TIMESTAMPTZ, "
                    "ADD COLUMN IF NOT EXISTS rejected_at TIMESTAMPTZ;"
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding verified_at and rejected_at columns to user_tokens: {e}")
                conn.rollback()

            # Add alert_metadata column to incidents table for provider-specific fields
            try:
                cursor.execute(
                    """
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS alert_metadata JSONB DEFAULT '{}'::jsonb;
                    """
                )
                logging.info(
                    "Added alert_metadata column to incidents table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding alert_metadata column to incidents: {e}")
                conn.rollback()

            # Migration: Add provider column to jenkins_deployment_events for multi-CI support
            try:
                cursor.execute(
                    """
                    ALTER TABLE jenkins_deployment_events
                    ADD COLUMN IF NOT EXISTS provider VARCHAR(50) DEFAULT 'jenkins';
                    """
                )
                logging.info("Added provider column to jenkins_deployment_events table (if not exists).")
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding provider column to jenkins_deployment_events: {e}")
                conn.rollback()

            try:
                cursor.execute(
                    """
                    ALTER TABLE user_manual_vms
                    ADD COLUMN IF NOT EXISTS ssh_username VARCHAR(255);
                    """
                )
                logging.info(
                    "Ensured ssh_username column exists on user_manual_vms table."
                )
                conn.commit()
            except Exception as e:
                logging.warning(
                    f"Error ensuring ssh_username column on user_manual_vms: {e}"
                )
            try:
                cursor.execute(
                    """
                    ALTER TABLE user_manual_vms
                    ADD COLUMN IF NOT EXISTS connection_verified BOOLEAN DEFAULT FALSE;
                    """
                )
                logging.info(
                    "Added connection_verified column to user_manual_vms table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                conn.rollback()
                logging.warning(
                    f"Error adding connection_verified column to user_manual_vms: {e}"
                )
            # Add slack_message_ts column to incidents table for Slack message updates
            try:
                cursor.execute(
                    """
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS slack_message_ts VARCHAR(50);
                    """
                )
                conn.commit()
            except Exception as e:
                logging.warning(
                    f"Error adding slack_message_ts column to incidents: {e}"
                )
                conn.rollback()

            # Add google_chat_message_name column to incidents table for Google Chat message updates
            try:
                cursor.execute(
                    """
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS google_chat_message_name VARCHAR(255);
                    """
                )
                conn.commit()
            except Exception as e:
                logging.error(
                    f"Failed to add google_chat_message_name column to incidents: {e}"
                )
                conn.rollback()

            # Ensure alert_environment exists on incidents. It's in the base
            # CREATE TABLE, but that only helps fresh installs; older databases
            # created before the column was added need this idempotent backfill
            # so inserts that populate it (incident.io/jenkins alert ingestion)
            # don't fail.
            try:
                cursor.execute(
                    """
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS alert_environment TEXT;
                    """
                )
                conn.commit()
            except Exception as e:
                logging.warning(
                    f"Error adding alert_environment column to incidents: {e}"
                )
                conn.rollback()

            # Add pagerduty_note_id column to incidents: id of the RCA note posted back
            # to the PagerDuty incident ('pending' while a post is in flight)
            try:
                cursor.execute(
                    """
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS pagerduty_note_id VARCHAR(64);
                    """
                )
                conn.commit()
            except Exception:
                logging.exception("Failed to add pagerduty_note_id column to incidents")
                conn.rollback()

            # Add incidentio_update_id column to incidents: id of the RCA update posted
            # back to the incident.io incident ('pending' while a post is in flight)
            try:
                cursor.execute(
                    """
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS incidentio_update_id VARCHAR(64);
                    """
                )
                conn.commit()
            except Exception:
                logging.exception("Failed to add incidentio_update_id column to incidents")
                conn.rollback()

            # Add servicenow_note_id column to incidents: marker of the RCA work note posted
            # back to the ServiceNow incident ('pending' while a post is in flight)
            try:
                cursor.execute(
                    """
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS servicenow_note_id VARCHAR(64);
                    """
                )
                conn.commit()
            except Exception:
                logging.exception("Failed to add servicenow_note_id column to incidents")
                conn.rollback()

            # Migration: Add active_tab column to incidents for UI state persistence
            try:
                cursor.execute(
                    """
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS active_tab VARCHAR(10) DEFAULT 'thoughts';
                    """
                )
                logging.info(
                    "Added active_tab column to incidents table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding active_tab column to incidents: {e}")
                conn.rollback()

            # Add correlated_alert_count column to incidents table
            try:
                cursor.execute("""
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS correlated_alert_count INTEGER DEFAULT 0;
                """)
                logging.info(
                    "Added correlated_alert_count column to incidents table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(
                    f"Error adding correlated_alert_count column to incidents: {e}"
                )
                conn.rollback()

            # Add affected_services column to incidents table
            try:
                cursor.execute("""
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS affected_services TEXT[] DEFAULT '{}';
                """)
                logging.info(
                    "Added affected_services column to incidents table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(
                    f"Error adding affected_services column to incidents: {e}"
                )
                conn.rollback()

            # Add recurrence_of_incident_id column to incidents table
            # (root-cause dedup layer 1: pointer to the anchor incident this one
            # is a recurrence of; index name/shape consumed verbatim by layer 2)
            try:
                cursor.execute("""
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS recurrence_of_incident_id UUID REFERENCES incidents(id) ON DELETE SET NULL;
                """)
                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS idx_incidents_recurrence
                        ON incidents(recurrence_of_incident_id)
                        WHERE recurrence_of_incident_id IS NOT NULL;
                """)
                logging.info(
                    "Added recurrence_of_incident_id column to incidents table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(
                    f"Error adding recurrence_of_incident_id column to incidents: {e}"
                )
                conn.rollback()

            # Add visualization columns to incidents table
            try:
                cursor.execute("""
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS visualization_code TEXT,
                    ADD COLUMN IF NOT EXISTS visualization_updated_at TIMESTAMPTZ;
                """)
                logging.info(
                    "Added visualization_code and visualization_updated_at columns to incidents table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(
                    f"Error adding visualization columns to incidents: {e}"
                )
                conn.rollback()

            # Add fix-type columns to incident_suggestions for code fix suggestions
            try:
                cursor.execute(
                    """
                    ALTER TABLE incident_suggestions
                    ADD COLUMN IF NOT EXISTS file_path TEXT,
                    ADD COLUMN IF NOT EXISTS original_content TEXT,
                    ADD COLUMN IF NOT EXISTS suggested_content TEXT,
                    ADD COLUMN IF NOT EXISTS user_edited_content TEXT,
                    ADD COLUMN IF NOT EXISTS repository TEXT,
                    ADD COLUMN IF NOT EXISTS pr_url TEXT,
                    ADD COLUMN IF NOT EXISTS pr_number INTEGER,
                    ADD COLUMN IF NOT EXISTS created_branch TEXT,
                    ADD COLUMN IF NOT EXISTS applied_at TIMESTAMP;
                    """
                )
                logging.info(
                    "Added fix-type columns to incident_suggestions table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(
                    f"Error adding fix-type columns to incident_suggestions: {e}"
                )
                conn.rollback()

            # Add execution-tracking columns to incident_suggestions
            try:
                cursor.execute(
                    """
                    ALTER TABLE incident_suggestions
                    ADD COLUMN IF NOT EXISTS executed_at TIMESTAMP,
                    ADD COLUMN IF NOT EXISTS execution_session_id UUID,
                    ADD COLUMN IF NOT EXISTS execution_status VARCHAR(20);
                    """
                )
                logging.info(
                    "Added execution-tracking columns to incident_suggestions table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(
                    f"Error adding execution-tracking columns to incident_suggestions: {e}"
                )
                conn.rollback()

            # Add rationale and undo columns to incident_suggestions (Next Steps v3)
            try:
                cursor.execute(
                    """
                    ALTER TABLE incident_suggestions
                    ADD COLUMN IF NOT EXISTS rationale TEXT,
                    ADD COLUMN IF NOT EXISTS undo TEXT;
                    """
                )
                logging.info(
                    "Added rationale/undo columns to incident_suggestions table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(
                    f"Error adding rationale/undo columns to incident_suggestions: {e}"
                )
                conn.rollback()

            # Migration: Add summary column to incident_suggestions
            try:
                cursor.execute(
                    """
                    ALTER TABLE incident_suggestions
                    ADD COLUMN IF NOT EXISTS summary TEXT;
                    """
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding summary column to incident_suggestions: {e}")
                conn.rollback()

            # Migration: Create postmortems table if it doesn't exist
            # Note: 'resolved' is now a valid incident status value.
            # The incidents.status column is VARCHAR so no ALTER Table is needed.
            try:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS postmortems (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        incident_id UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
                        user_id VARCHAR(255) NOT NULL,
                        content TEXT,
                        generated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        confluence_page_id TEXT,
                        confluence_page_url TEXT,
                        confluence_exported_at TIMESTAMP,
                        notion_page_id TEXT,
                        notion_page_url TEXT,
                        notion_exported_at TIMESTAMP,
                        notion_database_id TEXT,
                        generation_session_id VARCHAR(255),
                        current_version_id UUID
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_postmortems_incident_id ON postmortems(incident_id);
                    CREATE INDEX IF NOT EXISTS idx_postmortems_user_id ON postmortems(user_id);
                """)
                logging.info(
                    "Created postmortems table (if not exists)."
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error creating postmortems table: {e}")
                conn.rollback()

            # Create indexes for performance
            indexes = [
                "CREATE INDEX IF NOT EXISTS idx_user_tokens_last_activity ON user_tokens(last_activity);",
                "CREATE INDEX IF NOT EXISTS idx_user_tokens_active ON user_tokens(user_id, is_active);",
                "CREATE INDEX IF NOT EXISTS idx_user_tokens_slack_team ON user_tokens(provider, subscription_id) WHERE provider = 'slack' AND subscription_id IS NOT NULL;",
                "CREATE INDEX IF NOT EXISTS idx_user_tokens_google_chat_domain ON user_tokens(provider, subscription_name) WHERE provider = 'google_chat' AND subscription_name IS NOT NULL;",
                "CREATE INDEX IF NOT EXISTS idx_user_manual_vms_user_id ON user_manual_vms(user_id);",
                "CREATE INDEX IF NOT EXISTS idx_user_manual_vms_key ON user_manual_vms(user_id, ssh_key_id);",
                "CREATE INDEX IF NOT EXISTS idx_user_manual_vms_connection_verified ON user_manual_vms(user_id, connection_verified);",
                "CREATE INDEX IF NOT EXISTS idx_user_preferences_user_key ON user_preferences(user_id, preference_key);",
                "CREATE INDEX IF NOT EXISTS idx_aurora_deployments_user_id ON aurora_deployments(user_id);",
                "CREATE INDEX IF NOT EXISTS idx_aurora_deployments_project_id ON aurora_deployments(project_id);",
                "CREATE INDEX IF NOT EXISTS idx_aurora_deployments_deployment_id ON aurora_deployments(deployment_id);",
                "CREATE INDEX IF NOT EXISTS idx_aurora_deployments_status ON aurora_deployments(status);",
                "CREATE INDEX IF NOT EXISTS idx_deployment_tasks_user ON deployment_tasks(user_id);",
                "CREATE INDEX IF NOT EXISTS idx_deployment_tasks_task_id ON deployment_tasks(task_id);",
                "CREATE INDEX IF NOT EXISTS idx_deployment_tasks_status ON deployment_tasks(status);",
                "CREATE INDEX IF NOT EXISTS idx_deployment_tasks_updated_at ON deployment_tasks(updated_at);",
                "CREATE INDEX IF NOT EXISTS idx_llm_usage_user_timestamp ON llm_usage_tracking(user_id, timestamp);",
                "CREATE INDEX IF NOT EXISTS idx_llm_usage_session ON llm_usage_tracking(session_id);",
                "CREATE INDEX IF NOT EXISTS idx_llm_usage_model ON llm_usage_tracking(model_name);",
                "CREATE INDEX IF NOT EXISTS idx_llm_usage_timestamp ON llm_usage_tracking(timestamp);",
            ]

            for index_sql in indexes:
                try:
                    cursor.execute(index_sql)
                    logging.info(
                        f"Index created: {index_sql.split()[5]}"
                    )  # Extract index name
                except Exception as e:
                    logging.warning(f"Error creating index: {e}")
                    conn.rollback()

            # Migration: Add Jira columns to postmortems table
            try:
                cursor.execute("""
                    ALTER TABLE postmortems ADD COLUMN IF NOT EXISTS jira_issue_id TEXT;
                    ALTER TABLE postmortems ADD COLUMN IF NOT EXISTS jira_issue_key TEXT;
                    ALTER TABLE postmortems ADD COLUMN IF NOT EXISTS jira_issue_url TEXT;
                    ALTER TABLE postmortems ADD COLUMN IF NOT EXISTS jira_exported_at TIMESTAMP;
                """)
                logging.info("Added Jira columns to postmortems table (if not exist).")
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding Jira columns to postmortems: {e}")
                conn.rollback()

            # Migration: Add Notion columns to postmortems table
            try:
                cursor.execute("""
                    ALTER TABLE postmortems
                        ADD COLUMN IF NOT EXISTS notion_page_id TEXT,
                        ADD COLUMN IF NOT EXISTS notion_page_url TEXT,
                        ADD COLUMN IF NOT EXISTS notion_exported_at TIMESTAMP,
                        ADD COLUMN IF NOT EXISTS notion_database_id TEXT;
                """)
                logging.info("Added Notion columns to postmortems table (if not exist).")
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding Notion columns to postmortems: {e}")
                conn.rollback()

            # Migration: Normalized postmortem_exports table — one row per
            # (postmortem, destination) instead of per-destination columns.
            # Future destinations (Linear, Slack Canvas, GDocs) are inserts,
            # not ALTER TABLEs.
            try:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS postmortem_exports (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        postmortem_id UUID NOT NULL REFERENCES postmortems(id) ON DELETE CASCADE,
                        org_id VARCHAR(255) NOT NULL,
                        destination VARCHAR(50) NOT NULL,
                        external_id TEXT,
                        external_key TEXT,
                        external_url TEXT,
                        external_database_id TEXT,
                        exported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE (postmortem_id, destination)
                    );
                    CREATE INDEX IF NOT EXISTS idx_postmortem_exports_postmortem
                        ON postmortem_exports(postmortem_id);
                    CREATE INDEX IF NOT EXISTS idx_postmortem_exports_org_dest
                        ON postmortem_exports(org_id, destination);
                """)
                logging.info("Created postmortem_exports table (if not exists).")
                conn.commit()
            except Exception as e:
                logging.warning(f"Error creating postmortem_exports table: {e}")
                conn.rollback()

            # Backfill postmortem_exports from legacy columns (idempotent)
            try:
                cursor.execute("""
                    INSERT INTO postmortem_exports (postmortem_id, org_id, destination, external_id, external_url, exported_at)
                    SELECT id, org_id, 'confluence', confluence_page_id, confluence_page_url, confluence_exported_at
                    FROM postmortems
                    WHERE confluence_page_id IS NOT NULL AND org_id IS NOT NULL
                    ON CONFLICT (postmortem_id, destination) DO NOTHING;

                    INSERT INTO postmortem_exports (postmortem_id, org_id, destination, external_id, external_key, external_url, exported_at)
                    SELECT id, org_id, 'jira', jira_issue_id, jira_issue_key, jira_issue_url, jira_exported_at
                    FROM postmortems
                    WHERE jira_issue_id IS NOT NULL AND org_id IS NOT NULL
                    ON CONFLICT (postmortem_id, destination) DO NOTHING;

                    INSERT INTO postmortem_exports (postmortem_id, org_id, destination, external_id, external_url, external_database_id, exported_at)
                    SELECT id, org_id, 'notion', notion_page_id, notion_page_url, notion_database_id, notion_exported_at
                    FROM postmortems
                    WHERE notion_page_id IS NOT NULL AND org_id IS NOT NULL
                    ON CONFLICT (postmortem_id, destination) DO NOTHING;
                """)
                logging.info("Backfilled postmortem_exports from legacy columns.")
                conn.commit()
            except Exception as e:
                logging.warning(f"Error backfilling postmortem_exports: {e}")
                conn.rollback()

            # Create postmortem_versions table for version history
            try:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS postmortem_versions (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        postmortem_id UUID NOT NULL REFERENCES postmortems(id) ON DELETE CASCADE,
                        org_id VARCHAR(255) NOT NULL,
                        user_id VARCHAR(255) NOT NULL,
                        content TEXT NOT NULL,
                        version_number INTEGER NOT NULL DEFAULT 1,
                        source VARCHAR(50) NOT NULL DEFAULT 'manual',
                        generation_session_id VARCHAR(255),
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE INDEX IF NOT EXISTS idx_postmortem_versions_postmortem
                        ON postmortem_versions(postmortem_id, version_number DESC);
                    CREATE INDEX IF NOT EXISTS idx_postmortem_versions_org
                        ON postmortem_versions(org_id);
                """)
                logging.info("Created postmortem_versions table (if not exists).")
                conn.commit()
            except Exception as e:
                logging.warning(f"Error creating postmortem_versions table: {e}")
                conn.rollback()

            # Migrations: postmortem columns for existing deployments
            try:
                cursor.execute("""
                    ALTER TABLE postmortems ADD COLUMN IF NOT EXISTS generation_session_id VARCHAR(255);
                    ALTER TABLE postmortems ADD COLUMN IF NOT EXISTS current_version_id UUID;
                    ALTER TABLE postmortem_versions ADD COLUMN IF NOT EXISTS generation_session_id VARCHAR(255);
                """)
                conn.commit()
            except Exception as e:
                conn.rollback()
                logging.warning(f"Migration for postmortem columns: {e}")

            # Migration: Add resolved_at, alert_fired_at, and investigation_started_at
            # columns to incidents table.
            #   - resolved_at:             when the incident was actually resolved
            #   - alert_fired_at:          when the upstream system raised the alert
            #   - investigation_started_at: when Aurora's RCA worker actually began work
            #                              (used to compute pickup latency / MTTD)
            try:
                cursor.execute("""
                    ALTER TABLE incidents
                    ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMP,
                    ADD COLUMN IF NOT EXISTS alert_fired_at TIMESTAMP,
                    ADD COLUMN IF NOT EXISTS investigation_started_at TIMESTAMP;
                """)
                logging.info("Added resolved_at, alert_fired_at, and investigation_started_at columns to incidents table (if not exist).")
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding resolved_at/alert_fired_at/investigation_started_at to incidents: {e}")
                conn.rollback()

            # When the report (aurora_summary) was last written. analyzed_at is
            # set once and stays put when a continuation rewrites the report,
            # so it cannot say whether the incident was resolved before or
            # after the text the reader is looking at.
            try:
                cursor.execute(
                    "ALTER TABLE incidents ADD COLUMN IF NOT EXISTS aurora_summary_at TIMESTAMP;"
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding aurora_summary_at to incidents: {e}")
                conn.rollback()

            # When the alert source last said the incident was open (PagerDuty:
            # a trigger, acknowledge or reopen). A reopen clears resolved_at, so
            # this is what lets a late copy of an earlier resolve be told from
            # a new one.
            try:
                cursor.execute(
                    "ALTER TABLE incidents ADD COLUMN IF NOT EXISTS last_open_event_at TIMESTAMP;"
                )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding last_open_event_at to incidents: {e}")
                conn.rollback()

            # NOTE: We intentionally do NOT backfill resolved_at from updated_at:
            # updated_at is bumped on every PATCH (summary, aurora status, active-tab,
            # etc.), so it would stamp the last metadata change rather than the true
            # resolution time and skew MTTR for legacy incidents. Leave legacy
            # resolved_at as NULL — those rows will simply not contribute to MTTR.

            # Indexes for SRE metrics queries. These queries are org-scoped via
            # RLS (SET myapp.current_org_id) and do not filter by user_id in their
            # WHERE clauses, so user_id as a leading column would not contribute
            # to selectivity. Index only the columns actually used as predicates.
            # We DROP any earlier (user_id, ...) variants so dev/staging environments
            # that saw the first definition get the corrected indexes on next boot.
            try:
                cursor.execute("""
                    DROP INDEX IF EXISTS idx_incidents_resolved_at;
                    DROP INDEX IF EXISTS idx_incidents_service_started;

                    CREATE INDEX IF NOT EXISTS idx_incidents_resolved_at
                    ON incidents(resolved_at DESC) WHERE resolved_at IS NOT NULL;

                    CREATE INDEX IF NOT EXISTS idx_incidents_service_started
                    ON incidents(alert_service, started_at DESC);
                """)
                logging.info("Created SRE metrics indexes on incidents table.")
                conn.commit()
            except Exception as e:
                logging.warning(f"Error creating SRE metrics indexes: {e}")
                conn.rollback()

            # View creation moved to after org_id migration (see below)

            # Early migration: ensure org_id column exists on all tables
            # before RLS policies try to reference it.
            # Commit per-table to avoid holding ACCESS EXCLUSIVE locks across
            # the entire loop (the session-level lock_timeout set above still
            # applies to each individual ALTER).
            _org_id_tables = list(set(rls_tables + [
                "users", "workspaces", "aurora_deployments",
                "cloud_feed_metadata", "cloud_ingestion_state",
                "pagerduty_events", "opsgenie_events", "servicenow_events", "knowledge_base_memory",
                "knowledge_base_documents",
            ]))
            for tbl in _org_id_tables:
                try:
                    cursor.execute(
                        f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS org_id VARCHAR(255);"
                    )
                    conn.commit()
                except Exception as e:
                    logging.warning(f"Early org_id migration for {tbl}: {e}")
                    conn.rollback()

            # Create org_id-dependent indexes after the migration above
            org_id_indexes = [
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_user_prefs_with_org ON user_preferences(user_id, org_id, preference_key) WHERE org_id IS NOT NULL;",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_user_prefs_null_org ON user_preferences(user_id, preference_key) WHERE org_id IS NULL;",
            ]
            for index_sql in org_id_indexes:
                try:
                    cursor.execute(index_sql)
                    logging.info(f"Index created: {index_sql.split()[5]}")
                except Exception as e:
                    logging.warning(f"Error creating index: {e}")
                    conn.rollback()
            conn.commit()

            # DO NOT add k8s_clusters to RLS tables as views don't support RLS
            # Apply RLS policies to tables only
            for table_name in rls_tables:
                try:
                    cursor.execute(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY;")
                    logging.info(f"RLS enabled on table '{table_name}'.")
                    cursor.execute(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY;")
                    logging.info(f"RLS forced on table '{table_name}'.")

                    # RLS condition: deny access when org_id context is not set (default-deny).
                    # All code paths must SET myapp.current_org_id before querying.
                    _rls_using = f"""
                        org_id IS NOT NULL
                        AND COALESCE(current_setting('myapp.current_org_id', true), '') != ''
                        AND org_id = current_setting('myapp.current_org_id', true)::text
                    """

                    # SELECT policy
                    cursor.execute(f"""
                        DO $$ BEGIN
                            DROP POLICY IF EXISTS select_by_org ON {table_name};
                            CREATE POLICY select_by_org ON {table_name}
                            FOR SELECT USING ({_rls_using});
                        END $$;
                    """)

                    # Drop legacy user-based policies if they exist
                    for old_policy in ['select_by_user', 'insert_by_user', 'update_by_user', 'delete_by_user']:
                        cursor.execute(f"""
                            DO $$ BEGIN
                                DROP POLICY IF EXISTS {old_policy} ON {table_name};
                            EXCEPTION WHEN undefined_object THEN NULL;
                            END $$;
                        """)

                    # CRUD policies for ALL rls_tables (not just a subset)
                    cursor.execute(f"""
                        DO $$ BEGIN
                            DROP POLICY IF EXISTS insert_by_org ON {table_name};
                            CREATE POLICY insert_by_org ON {table_name}
                            FOR INSERT WITH CHECK ({_rls_using});
                        END $$;
                    """)
                    cursor.execute(f"""
                        DO $$ BEGIN
                            DROP POLICY IF EXISTS update_by_org ON {table_name};
                            CREATE POLICY update_by_org ON {table_name}
                            FOR UPDATE USING ({_rls_using});
                        END $$;
                    """)
                    cursor.execute(f"""
                        DO $$ BEGIN
                            DROP POLICY IF EXISTS delete_by_org ON {table_name};
                            CREATE POLICY delete_by_org ON {table_name}
                            FOR DELETE USING ({_rls_using});
                        END $$;
                    """)

                    cursor.execute(
                        f"SELECT policyname, qual FROM pg_policies WHERE tablename = '{table_name}';"
                    )
                    policies = cursor.fetchall()
                    logging.info(f"RLS policies for table '{table_name}': {policies}")
                    conn.commit()
                except Exception as e:
                    logging.warning(f"RLS setup for table '{table_name}' deferred (will retry on next restart): {e}")
                    conn.rollback()

            # Commit table creation and RLS before running migrations
            conn.commit()

            # The MCP server must resolve a bearer token to (user_id, org_id) before
            # it knows which org the request belongs to. This policy permits SELECT
            # when the session explicitly opts in via myapp.mcp_token_resolve='true'.
            cursor.execute("""
                DO $$ BEGIN
                    DROP POLICY IF EXISTS select_by_token_resolve ON mcp_tokens;
                    CREATE POLICY select_by_token_resolve ON mcp_tokens
                    FOR SELECT USING (
                        current_setting('myapp.mcp_token_resolve', true) = 'true'
                    );
                END $$;
            """)
            cursor.execute("""
                DO $$ BEGIN
                    DROP POLICY IF EXISTS update_by_token_resolve ON mcp_tokens;
                    CREATE POLICY update_by_token_resolve ON mcp_tokens
                    FOR UPDATE USING (
                        current_setting('myapp.mcp_token_resolve', true) = 'true'
                    );
                END $$;
            """)
            logging.info("Added MCP token resolve RLS policies on mcp_tokens.")

            # kubectl agent token verification is a bootstrap auth query — the
            # agent connects with a Bearer token before any org context exists.
            # Same pattern as mcp_tokens: a permissive policy keyed on a session
            # variable so the handler can opt in to a scoped RLS bypass.
            cursor.execute("""
                DO $$ BEGIN
                    DROP POLICY IF EXISTS select_by_token_resolve ON kubectl_agent_tokens;
                    CREATE POLICY select_by_token_resolve ON kubectl_agent_tokens
                    FOR SELECT USING (
                        current_setting('myapp.kubectl_token_resolve', true) = 'true'
                    );
                END $$;
            """)
            cursor.execute("""
                DO $$ BEGIN
                    DROP POLICY IF EXISTS update_by_token_resolve ON kubectl_agent_tokens;
                    CREATE POLICY update_by_token_resolve ON kubectl_agent_tokens
                    FOR UPDATE USING (
                        current_setting('myapp.kubectl_token_resolve', true) = 'true'
                    );
                END $$;
            """)
            logging.info("Added kubectl token resolve RLS policies on kubectl_agent_tokens.")
            from utils.auth.service_tokens import migrate_tokens
            migrate_tokens(cursor)
            conn.commit()

            # The aurora CLI polls with a Bearer token before any org context
            # exists. Same pattern as the two token tables above.
            cursor.execute("""
                DO $$ BEGIN
                    DROP POLICY IF EXISTS select_by_token_resolve ON laptop_installs;
                    CREATE POLICY select_by_token_resolve ON laptop_installs
                    FOR SELECT USING (
                        current_setting('myapp.laptop_token_resolve', true) = 'true'
                    );
                END $$;
            """)
            cursor.execute("""
                DO $$ BEGIN
                    DROP POLICY IF EXISTS update_by_token_resolve ON laptop_installs;
                    CREATE POLICY update_by_token_resolve ON laptop_installs
                    FOR UPDATE USING (
                        current_setting('myapp.laptop_token_resolve', true) = 'true'
                    );
                END $$;
            """)
            logging.info("Added laptop token resolve RLS policies on laptop_installs.")

            conn.commit()

            # Migration: Add role column to users table for RBAC
            try:
                cursor.execute("SAVEPOINT sp_role_col")
                cursor.execute(
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS role VARCHAR(50) DEFAULT 'viewer';"
                )
                cursor.execute("RELEASE SAVEPOINT sp_role_col")
                logging.info(
                    "Added role column to users table (if not exists)."
                )
            except Exception as e:
                logging.warning(f"Error adding role column to users: {e}")
                cursor.execute("ROLLBACK TO SAVEPOINT sp_role_col")

            # Migration: Add must_change_password column to users table
            try:
                cursor.execute("SAVEPOINT sp_mcp_col")
                cursor.execute(
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN DEFAULT FALSE;"
                )
                cursor.execute("RELEASE SAVEPOINT sp_mcp_col")
            except Exception as e:
                logging.warning(f"Error adding must_change_password column: {e}")
                cursor.execute("ROLLBACK TO SAVEPOINT sp_mcp_col")

            # Migration: GitHub identity + one-time signup handoff (hosted
            # one-click website signup). github_user_id is UNIQUE — it is the
            # auto-login key, so two Aurora accounts must never claim the
            # same GitHub identity.
            try:
                cursor.execute("SAVEPOINT sp_gh_signup_cols")
                cursor.execute("""
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS github_user_id BIGINT;
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS github_login VARCHAR(255);
                    -- Host that issued github_user_id (NULL = github.com, from before
                    -- enterprise hosts were supported). IDs are unique per host only.
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS github_host VARCHAR(255);
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS signup_handoff_hash VARCHAR(64);
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS signup_handoff_expires_at TIMESTAMP;
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_users_github_user_id
                        ON users (github_user_id) WHERE github_user_id IS NOT NULL;
                """)
                cursor.execute("RELEASE SAVEPOINT sp_gh_signup_cols")
            except Exception as e:
                logging.warning(f"Error adding GitHub signup columns: {e}")
                cursor.execute("ROLLBACK TO SAVEPOINT sp_gh_signup_cols")

            # Migration: Slack identity (one-click "Add to Slack" signup and
            # "Sign in with Slack"). The (team, user) pair is the auto-login
            # key, so it is UNIQUE like github_user_id.
            try:
                cursor.execute("SAVEPOINT sp_slack_identity_cols")
                cursor.execute("""
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS slack_team_id VARCHAR(32);
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS slack_user_id VARCHAR(32);
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_users_slack_identity
                        ON users (slack_team_id, slack_user_id)
                        WHERE slack_user_id IS NOT NULL;
                """)
                cursor.execute("RELEASE SAVEPOINT sp_slack_identity_cols")
            except Exception as e:
                logging.warning(f"Error adding Slack identity columns: {e}")
                cursor.execute("ROLLBACK TO SAVEPOINT sp_slack_identity_cols")

            # Migration: a person's timezone, like America/Los_Angeles. A
            # Dynamic alerting text keeps to weekday daytime on the clock of
            # the person being texted (Settings, Account).
            try:
                cursor.execute("SAVEPOINT sp_users_timezone")
                cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS timezone VARCHAR(64);")
                cursor.execute("RELEASE SAVEPOINT sp_users_timezone")
            except Exception as e:
                logging.warning(f"Error adding the users timezone column: {e}")
                cursor.execute("ROLLBACK TO SAVEPOINT sp_users_timezone")

            # Migration: SAML SSO identity. The IdP's subject is only unique
            # within that org's IdP, so the auto-login key is (org, subject).
            try:
                cursor.execute("SAVEPOINT sp_sso_cols")
                cursor.execute("""
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS sso_subject TEXT;
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_users_org_sso_subject
                        ON users (org_id, sso_subject) WHERE sso_subject IS NOT NULL;
                """)
                cursor.execute("RELEASE SAVEPOINT sp_sso_cols")
            except Exception as e:
                logging.warning(f"Error adding SSO columns: {e}")
                cursor.execute("ROLLBACK TO SAVEPOINT sp_sso_cols")

            # Migration: SCIM identity. What the IdP calls the user (userName,
            # externalId), kept as sent so its lookups and comparisons match.
            try:
                cursor.execute("SAVEPOINT sp_scim_cols")
                cursor.execute("""
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS scim_user_name TEXT;
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS scim_external_id TEXT;
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS scim_email_sent BOOLEAN;
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_users_org_scim_user_name
                        ON users (org_id, LOWER(scim_user_name)) WHERE scim_user_name IS NOT NULL;
                """)
                cursor.execute("RELEASE SAVEPOINT sp_scim_cols")
            except Exception as e:
                logging.warning(f"Error adding SCIM columns: {e}")
                cursor.execute("ROLLBACK TO SAVEPOINT sp_scim_cols")

            conn.commit()

            # Migration: Add org_id column to users and all org-scoped tables
            org_id_tables = [
                "users", "user_tokens", "user_connections", "user_manual_vms",
                "user_preferences", "workspaces", "aurora_deployments",
                "deployment_tasks", "deployments", "chat_sessions",
                "llm_usage_tracking", "cloud_feed_metadata", "cloud_ingestion_state",
                "grafana_alerts", "datadog_events", "netdata_alerts",
                "pagerduty_events", "opsgenie_events", "servicenow_events", "incidents", "incident_alerts",
                "rca_notification_emails", "splunk_alerts", "elastic_alerts",
                "jenkins_deployment_events", "dynatrace_problems",
                "bigpanda_events", "kubectl_agent_tokens",
                "cloudwatch_alarms",
                "mcp_tokens", "kubeconfig_clusters",
                "k8s_pods", "k8s_nodes", "k8s_node_conditions",
                "k8s_services", "k8s_deployments", "k8s_ingresses",
                "k8s_pod_metrics", "k8s_node_metrics",
                "cloud_billing_usage", "provider_metrics",
                "knowledge_base_memory", "knowledge_base_documents",
                "postmortems",
                "incident_lifecycle_events",
                "connected_repos",
                "slack_channels",
            ]
            for tbl in org_id_tables:
                try:
                    cursor.execute(f"SAVEPOINT sp_org_id_{tbl}")
                    cursor.execute(
                        f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS org_id VARCHAR(255);"
                    )
                    cursor.execute(f"RELEASE SAVEPOINT sp_org_id_{tbl}")
                except Exception as e:
                    logging.warning(f"Error adding org_id to {tbl}: {e}")
                    cursor.execute(f"ROLLBACK TO SAVEPOINT sp_org_id_{tbl}")

            # Migration: Add org_id to incident child tables (linked via incident_id, not user_id)
            # Uses the same discovery query defined in org_backfill.py — single source of truth.
            from utils.db.org_backfill import _INCIDENT_CHILD_TABLES_SQL
            try:
                cursor.execute("SAVEPOINT sp_discover_child")
                cursor.execute(_INCIDENT_CHILD_TABLES_SQL)
                incident_child_tables = [row[0] for row in cursor.fetchall()]
                cursor.execute("RELEASE SAVEPOINT sp_discover_child")
            except Exception as e:
                logging.warning(f"Error discovering incident child tables: {e}")
                try:
                    cursor.execute("ROLLBACK TO SAVEPOINT sp_discover_child")
                except Exception:
                    logging.debug("ROLLBACK TO SAVEPOINT also failed for sp_discover_child")
                incident_child_tables = ["incident_thoughts", "incident_citations", "incident_suggestions"]
            for tbl in incident_child_tables:
                try:
                    cursor.execute(f"SAVEPOINT sp_org_id_{tbl}")
                    cursor.execute(
                        f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS org_id VARCHAR(255);"
                    )
                    cursor.execute(f"RELEASE SAVEPOINT sp_org_id_{tbl}")
                except Exception as e:
                    logging.warning(f"Error adding org_id to {tbl}: {e}")
                    cursor.execute(f"ROLLBACK TO SAVEPOINT sp_org_id_{tbl}")

            # Add execution-tracking columns to incident_citations
            for col_def in [
                "duration_ms INTEGER",
                "status VARCHAR(20) DEFAULT 'success'",
                "error_message TEXT",
            ]:
                col_name = col_def.split()[0]
                try:
                    cursor.execute(f"SAVEPOINT sp_cit_{col_name}")
                    cursor.execute(
                        f"ALTER TABLE incident_citations ADD COLUMN IF NOT EXISTS {col_def};"
                    )
                    cursor.execute(f"RELEASE SAVEPOINT sp_cit_{col_name}")
                except Exception as e:
                    logging.warning(f"Error adding {col_name} to incident_citations: {e}")
                    cursor.execute(f"ROLLBACK TO SAVEPOINT sp_cit_{col_name}")

            # Add tool_call_id to execution_steps for precise citation matching
            try:
                cursor.execute("SAVEPOINT sp_es_tcid")
                cursor.execute(
                    "ALTER TABLE execution_steps ADD COLUMN IF NOT EXISTS tool_call_id VARCHAR(255);"
                )
                cursor.execute("RELEASE SAVEPOINT sp_es_tcid")
            except Exception as e:
                logging.warning(f"Error adding tool_call_id to execution_steps: {e}")
                cursor.execute("ROLLBACK TO SAVEPOINT sp_es_tcid")

            # Regular chats record their tool calls too, so incident_id is
            # optional. Checked first: DROP NOT NULL takes an ACCESS EXCLUSIVE
            # lock, which every boot would otherwise take again.
            try:
                cursor.execute("SAVEPOINT sp_es_chat")
                cursor.execute(
                    "SELECT a.attnotnull FROM pg_attribute a "
                    "WHERE a.attrelid = 'execution_steps'::regclass AND a.attname = 'incident_id'"
                )
                row = cursor.fetchone()
                if row and row[0]:
                    cursor.execute(
                        "ALTER TABLE execution_steps ALTER COLUMN incident_id DROP NOT NULL;"
                    )
                cursor.execute("RELEASE SAVEPOINT sp_es_chat")
            except Exception as e:
                logging.warning(f"Error relaxing execution_steps.incident_id: {e}")
                cursor.execute("ROLLBACK TO SAVEPOINT sp_es_chat")
            # The chat audit's indexes are built concurrently after this
            # transaction commits (see utils/db/chat_audit_indexes.py).

            # DB triggers: auto-inherit org_id from parent incident on INSERT.
            # This means no INSERT statement in the codebase ever needs to set
            # org_id on these tables — the trigger handles it unconditionally.
            for tbl in incident_child_tables:
                fn_name = f"fn_{tbl}_inherit_org_id"
                trg_name = f"trg_{tbl}_inherit_org_id"
                try:
                    cursor.execute(f"SAVEPOINT sp_trg_{tbl}")
                    cursor.execute(f"""
                        CREATE OR REPLACE FUNCTION {fn_name}()
                        RETURNS TRIGGER AS $trg$
                        BEGIN
                            -- Rows without a parent incident (chat tool calls in
                            -- execution_steps) keep the org_id they were inserted with.
                            NEW.org_id := COALESCE(
                                (SELECT org_id FROM incidents WHERE id = NEW.incident_id),
                                NEW.org_id
                            );
                            RETURN NEW;
                        END;
                        $trg$ LANGUAGE plpgsql;

                        DROP TRIGGER IF EXISTS {trg_name} ON {tbl};
                        CREATE TRIGGER {trg_name}
                            BEFORE INSERT ON {tbl}
                            FOR EACH ROW
                            EXECUTE FUNCTION {fn_name}();
                    """)
                    cursor.execute(f"RELEASE SAVEPOINT sp_trg_{tbl}")
                except Exception as e:
                    logging.warning(f"Error creating org_id trigger for {tbl}: {e}")
                    try:
                        cursor.execute(f"ROLLBACK TO SAVEPOINT sp_trg_{tbl}")
                    except Exception:
                        logging.debug(f"ROLLBACK TO SAVEPOINT also failed for sp_trg_{tbl}")

            # Add FK from users.org_id -> organizations.id (if not exists)
            try:
                cursor.execute("SAVEPOINT sp_org_fk")
                cursor.execute("""
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1 FROM pg_constraint
                            WHERE conname = 'users_org_id_fkey'
                        ) THEN
                            ALTER TABLE users
                            ADD CONSTRAINT users_org_id_fkey
                            FOREIGN KEY (org_id) REFERENCES organizations(id) ON DELETE SET NULL;
                        END IF;
                    END $$;
                """)
                cursor.execute("RELEASE SAVEPOINT sp_org_fk")
            except Exception as e:
                logging.warning(f"Error adding users.org_id FK: {e}")
                cursor.execute("ROLLBACK TO SAVEPOINT sp_org_fk")

            # Migration: normalize users.email to lowercase and enforce
            # case-insensitive uniqueness. Login matched email case-sensitively
            # while registration stored a lowercased copy, so a user typing any
            # capitalization got "Invalid credentials" and could then register a
            # duplicate row. Enforced in the DB so no code path can reintroduce it.
            try:
                cursor.execute("SAVEPOINT sp_email_ci")

                # Skip rows that would collide — genuine duplicates are reported
                # below, never merged, since picking a winner discards an account.
                cursor.execute("""
                    UPDATE users u
                    SET email = LOWER(u.email)
                    WHERE u.email <> LOWER(u.email)
                      AND NOT EXISTS (
                          SELECT 1 FROM users o
                          WHERE o.id <> u.id AND LOWER(o.email) = LOWER(u.email)
                      );
                """)
                if cursor.rowcount:
                    logging.info(
                        "Normalized %d mixed-case user email(s) to lowercase.",
                        cursor.rowcount,
                    )

                # Surface any remaining collisions for manual reconciliation.
                cursor.execute("""
                    SELECT LOWER(email), COUNT(*) FROM users
                    GROUP BY LOWER(email) HAVING COUNT(*) > 1;
                """)
                dupes = cursor.fetchall()
                for norm_email, dupe_count in dupes:
                    logging.error(
                        "Duplicate accounts share email %s (%d rows). "
                        "Case-insensitive unique index NOT applied. Reconcile these "
                        "accounts manually, then restart to enforce uniqueness.",
                        # /register does not validate email format, so a stored
                        # address can carry newlines and forge log lines here.
                        sanitize(norm_email), dupe_count,
                    )

                # Only safe to add the unique index once no collisions remain —
                # creating it with duplicates present would fail the whole
                # migration and, worse, imply the data is already clean.
                if not dupes:
                    cursor.execute(
                        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_lower "
                        "ON users (LOWER(email));"
                    )
                    logging.info("Enforced case-insensitive uniqueness on users.email.")

                cursor.execute("RELEASE SAVEPOINT sp_email_ci")
                conn.commit()
            except Exception as e:
                logging.warning(f"Error normalizing user emails: {e}")
                # Defensive: if the transaction is already aborted the rollback
                # itself raises, which at boot would take the whole server down
                # over a non-critical migration.
                try:
                    cursor.execute("ROLLBACK TO SAVEPOINT sp_email_ci")
                except Exception:
                    logging.debug("ROLLBACK TO SAVEPOINT also failed for sp_email_ci")

            # Backfill org_id on all data tables — single source of truth
            # in utils/db/org_backfill.py.  Covers user-scoped tables (dynamic
            # discovery) AND incident child tables (via incident_id FK).
            try:
                from utils.db.org_backfill import backfill_all_users_at_boot
                backfill_all_users_at_boot(cursor)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error in org_id boot backfill: {e}")
                conn.rollback()

            # Repair: ensure every user with an org has the correct Casbin role.
            # Self-healing: org creators are promoted to admin even if role was viewer.
            try:
                from utils.auth.enforcer import assign_role_to_user, get_user_roles_in_org
                cursor.execute("""
                    SELECT u.id, u.role, u.org_id,
                           CASE WHEN o.created_by = u.id THEN TRUE ELSE FALSE END AS is_creator
                    FROM users u
                    LEFT JOIN organizations o ON u.org_id = o.id
                    WHERE u.org_id IS NOT NULL
                """)
                for uid, urole, uorg, is_creator in cursor.fetchall():
                    expected_role = "admin" if is_creator else (urole or "viewer")
                    current_casbin = get_user_roles_in_org(uid, uorg)
                    if not current_casbin or current_casbin != [expected_role]:
                        try:
                            if is_creator and urole != "admin":
                                cursor.execute("SAVEPOINT sp_role_repair")
                                cursor.execute(
                                    "UPDATE users SET role = 'admin' WHERE id = %s",
                                    (uid,),
                                )
                                cursor.execute("RELEASE SAVEPOINT sp_role_repair")
                            assign_role_to_user(uid, expected_role, uorg)
                            logging.info(
                                "Repaired Casbin role for user %s: %s -> %s (creator=%s)",
                                uid, current_casbin, expected_role, is_creator,
                            )
                        except Exception as casbin_err:
                            try:
                                cursor.execute("ROLLBACK TO SAVEPOINT sp_role_repair")
                            except Exception as rollback_err:
                                logging.warning(
                                    "Failed to roll back savepoint for user %s during role repair: %s",
                                    uid, rollback_err,
                                )
                            logging.warning(
                                "Failed to repair Casbin role for user %s: %s",
                                uid, casbin_err,
                            )
                conn.commit()
            except Exception as e:
                logging.warning(f"Error in Casbin role repair: {e}")
                conn.rollback()

            # Create org_id indexes for performance
            for tbl in org_id_tables:
                try:
                    cursor.execute(
                        f"CREATE INDEX IF NOT EXISTS idx_{tbl}_org_id ON {tbl}(org_id);"
                    )
                except Exception as e:
                    logging.warning(f"Error creating org_id index for {tbl}: {e}")

            # Migration: update UNIQUE constraints to include org_id
            # incidents: (source_type, source_alert_id, user_id) -> (org_id, source_type, source_alert_id, user_id)
            try:
                cursor.execute("""
                    DO $$
                    BEGIN
                        IF EXISTS (
                            SELECT 1 FROM pg_constraint
                            WHERE conname = 'incidents_source_type_source_alert_id_user_id_key'
                        ) THEN
                            ALTER TABLE incidents DROP CONSTRAINT incidents_source_type_source_alert_id_user_id_key;
                            ALTER TABLE incidents ADD CONSTRAINT incidents_org_source_alert_user_key
                                UNIQUE(org_id, source_type, source_alert_id, user_id);
                        END IF;
                    END $$;
                """)
            except Exception as e:
                logging.warning(f"Error migrating incidents UNIQUE constraint: {e}")
                conn.rollback()

            # knowledge_base_memory: UNIQUE(user_id) -> UNIQUE(user_id, org_id)
            try:
                cursor.execute("""
                    DO $$
                    BEGIN
                        IF EXISTS (
                            SELECT 1 FROM pg_constraint
                            WHERE conname = 'knowledge_base_memory_user_id_key'
                        ) THEN
                            ALTER TABLE knowledge_base_memory DROP CONSTRAINT knowledge_base_memory_user_id_key;
                            ALTER TABLE knowledge_base_memory ADD CONSTRAINT knowledge_base_memory_user_org_key
                                UNIQUE(user_id, org_id);
                        END IF;
                    END $$;
                """)
            except Exception as e:
                logging.warning(f"Error migrating knowledge_base_memory UNIQUE constraint: {e}")
                conn.rollback()

            # user_preferences: UNIQUE(user_id, preference_key) -> UNIQUE(user_id, org_id, preference_key)
            try:
                cursor.execute("""
                    DO $$
                    BEGIN
                        IF EXISTS (
                            SELECT 1 FROM pg_constraint
                            WHERE conname = 'user_preferences_user_id_preference_key_key'
                        ) THEN
                            ALTER TABLE user_preferences DROP CONSTRAINT user_preferences_user_id_preference_key_key;
                            ALTER TABLE user_preferences ADD CONSTRAINT user_preferences_user_org_pref_key
                                UNIQUE(user_id, org_id, preference_key);
                        END IF;
                    END $$;
                """)
            except Exception as e:
                logging.warning(f"Error migrating user_preferences UNIQUE constraint: {e}")
                conn.rollback()

            # rca_notification_emails: add UNIQUE(org_id, email) for org-scoped deduplication
            try:
                cursor.execute("""
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1 FROM pg_constraint
                            WHERE conname = 'rca_notification_emails_org_id_email_key'
                        ) THEN
                            ALTER TABLE rca_notification_emails ADD CONSTRAINT rca_notification_emails_org_id_email_key
                                UNIQUE(org_id, email);
                        END IF;
                    END $$;
                """)
            except Exception as e:
                logging.warning(f"Error adding rca_notification_emails org_email UNIQUE constraint: {e}")
                conn.rollback()

            # org_invitations: add expires_at column if missing
            try:
                cursor.execute("""
                    ALTER TABLE org_invitations ADD COLUMN IF NOT EXISTS
                        expires_at TIMESTAMP DEFAULT (NOW() + INTERVAL '7 days');
                """)
            except Exception as e:
                logging.warning(f"Error adding expires_at to org_invitations: {e}")
                conn.rollback()

            # Migration: Add onboarding_completed column to organizations table
            try:
                cursor.execute(
                    "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS onboarding_completed BOOLEAN DEFAULT FALSE;"
                )
                conn.commit()
                logging.info("Ensured onboarding_completed column exists on organizations table.")
            except Exception as e:
                logging.warning("Error adding onboarding_completed to organizations: %s", e)
                conn.rollback()

            # Migration: Add email verification columns to users table
            try:
                cursor.execute(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = 'users' AND column_name = 'email_verified'"
                )
                column_existed = cursor.fetchone() is not None

                cursor.execute("""
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified BOOLEAN DEFAULT FALSE;
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verification_code VARCHAR(64);
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verification_code_expires_at TIMESTAMP;
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verification_attempts INTEGER DEFAULT 0;
                """)

                if not column_existed:
                    cursor.execute("UPDATE users SET email_verified = TRUE;")
                    logging.info("Backfilled email_verified=TRUE for existing users.")

                conn.commit()
                logging.info("Ensured email verification columns exist on users table.")
            except Exception as e:
                conn.rollback()
                raise RuntimeError("Required email verification migration failed") from e

            # Migration: Add password reset columns to users table.
            # Mirrors the email_verification_* columns — a hashed one-time code,
            # its expiry, and an attempt counter so a stolen code can't be
            # brute-forced. Non-fatal: a deployment missing these columns should
            # lose "forgot password", not fail to boot.
            try:
                cursor.execute("""
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS password_reset_code VARCHAR(64);
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS password_reset_code_expires_at TIMESTAMP;
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS password_reset_attempts INTEGER DEFAULT 0;
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS password_reset_attempts_at TIMESTAMP;
                """)
                conn.commit()
                logging.info("Ensured password reset columns exist on users table.")
            except Exception as e:
                logging.warning("Error adding password reset columns to users: %s", e)
                conn.rollback()

            # Create k8s_clusters view (after org_id migration so the column exists)
            # DROP first because CREATE OR REPLACE VIEW cannot remove columns from an existing view
            try:
                cursor.execute("DROP VIEW IF EXISTS k8s_clusters;")
                create_clusters_view_sql = """
                    CREATE VIEW k8s_clusters AS
                    SELECT DISTINCT project_id, cluster_name, provider, user_id, org_id
                    FROM k8s_nodes
                    WHERE org_id = current_setting('myapp.current_org_id', true)::text;
                """
                cursor.execute(create_clusters_view_sql)
                logging.info("View 'k8s_clusters' created successfully.")
            except Exception as e:
                logging.warning(f"Error creating k8s_clusters view: {e}")
                conn.rollback()

            # Migration: De-duplicate organization names from before uniqueness was enforced.
            # Appends a short ID suffix to the newer duplicate(s) so names are unique going forward.
            try:
                cursor.execute("""
                    UPDATE organizations SET name = name || ' (' || LEFT(id, 8) || ')'
                    WHERE id IN (
                        SELECT id FROM (
                            SELECT id,
                                   ROW_NUMBER() OVER (PARTITION BY LOWER(name) ORDER BY created_at ASC) AS rn
                            FROM organizations
                        ) dupes WHERE rn > 1
                    );
                """)
                if cursor.rowcount > 0:
                    logging.info(f"De-duplicated {cursor.rowcount} organization name(s).")
            except Exception as e:
                logging.warning(f"Error de-duplicating organization names: {e}")
                conn.rollback()

            # artifacts: add category + description columns for memory system
            try:
                cursor.execute("""
                    ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS category VARCHAR(50);
                    ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS description TEXT;
                """)
                # Set default before NOT NULL so new rows inserted mid-migration are safe.
                # Pre-migration rows were all written by the artifact store (system-maintained),
                # so 'artifact' is the correct default and backfill value — see backfill note below.
                cursor.execute("""
                    ALTER TABLE artifacts ALTER COLUMN category SET DEFAULT 'artifact';
                """)
                # FORCE RLS is already active — temporarily disable so backfill can reach all rows
                cursor.execute("ALTER TABLE artifacts NO FORCE ROW LEVEL SECURITY")
                # Backfill legacy rows to 'artifact', NOT 'context': every pre-migration row was
                # created by services/artifacts/store.py:upsert_artifact_by_title, which inserts
                # category='artifact' and relies on ON CONFLICT (org_id, category, title) for
                # idempotency. Stamping them 'context' would make that conflict clause miss on
                # existing titles, so each subsequent agent/UI write would INSERT a duplicate row.
                cursor.execute("""
                    UPDATE artifacts SET category = 'artifact'
                    WHERE category IS NULL OR category = ''
                """)
                cursor.execute("ALTER TABLE artifacts FORCE ROW LEVEL SECURITY")
                # Now enforce NOT NULL — all existing rows guaranteed non-null
                cursor.execute("""
                    ALTER TABLE artifacts ALTER COLUMN category SET NOT NULL;
                """)
                # Replace legacy (org_id, title) uniqueness with (org_id, category, title)
                cursor.execute("""
                    DROP INDEX IF EXISTS idx_artifacts_org_title;
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_artifacts_org_cat_title
                        ON artifacts(org_id, category, title);
                    CREATE INDEX IF NOT EXISTS idx_artifacts_org_category
                        ON artifacts(org_id, category);
                """)
                conn.commit()
            except Exception as e:
                logging.error(f"CRITICAL: Failed to migrate artifacts table — memory writes will fail: {e}")
                conn.rollback()
                raise

            # artifacts: add last_edited_by_name to record the actual person who
            # last edited an entry (last_edited_by only stores 'user'/'agent').
            # NULL means an agent edit or a pre-migration human edit — the UI
            # falls back to the generic 'User'/'Agent' label in that case.
            try:
                cursor.execute("""
                    ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS last_edited_by_name VARCHAR(255);
                """)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding last_edited_by_name to artifacts: {e}")
                conn.rollback()

            # artifacts: add incident_id + generation_session_id for postmortem unification
            try:
                cursor.execute("""
                    ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS incident_id UUID REFERENCES incidents(id) ON DELETE CASCADE;
                    ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS generation_session_id VARCHAR(255);
                """)
                # Self-healing: older DBs shipped a NON-unique idx_artifacts_incident_id.
                # `CREATE UNIQUE INDEX IF NOT EXISTS` silently no-ops when a same-named
                # index already exists, so the postmortem upserts' `ON CONFLICT (incident_id)`
                # never finds its target. Detect that case and rebuild the index as unique.
                cursor.execute("""
                    DO $$
                    DECLARE
                        is_unique boolean;
                    BEGIN
                        SELECT indisunique INTO is_unique
                        FROM pg_index
                        WHERE indexrelid = 'idx_artifacts_incident_id'::regclass;

                        -- Existing index is not unique — drop so we can recreate it correctly
                        IF is_unique IS NOT NULL AND is_unique = false THEN
                            DROP INDEX idx_artifacts_incident_id;
                        END IF;
                    EXCEPTION
                        -- Index doesn't exist yet — nothing to drop
                        WHEN undefined_table THEN NULL;
                    END $$;
                """)
                # Drop duplicate incident_id values before the partial unique index, else
                # CREATE UNIQUE INDEX raises (swallowed below) and ON CONFLICT upserts break.
                # Keep best artifact per incident (content first, then newest), detach the rest.
                # Relax FORCE RLS or the UPDATE matches 0 rows (no org context here).
                cursor.execute("ALTER TABLE artifacts NO FORCE ROW LEVEL SECURITY")
                cursor.execute("""
                    WITH ranked AS (
                        SELECT id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY incident_id
                                   ORDER BY (content IS NOT NULL) DESC,
                                            updated_at DESC NULLS LAST,
                                            created_at DESC NULLS LAST,
                                            id DESC
                               ) AS rn
                        FROM artifacts
                        WHERE incident_id IS NOT NULL
                    )
                    UPDATE artifacts a
                    SET incident_id = NULL
                    FROM ranked r
                    WHERE a.id = r.id AND r.rn > 1
                """)
                if cursor.rowcount > 0:
                    logging.info(
                        f"Detached incident_id from {cursor.rowcount} duplicate artifact(s) "
                        "before creating unique index."
                    )
                cursor.execute("ALTER TABLE artifacts FORCE ROW LEVEL SECURITY")
                cursor.execute("""
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_artifacts_incident_id ON artifacts(incident_id) WHERE incident_id IS NOT NULL;
                """)
                # Drop FK constraint on postmortem_exports so it can reference artifact IDs
                cursor.execute("""
                    ALTER TABLE postmortem_exports DROP CONSTRAINT IF EXISTS postmortem_exports_postmortem_id_fkey;
                """)
                conn.commit()
            except Exception as e:
                logging.warning(f"Error adding incident_id/generation_session_id to artifacts: {e}")
                conn.rollback()

            # Migrate postmortem data into artifacts (idempotent)
            # Temporarily relax RLS on source tables so the migration works on managed Postgres
            # (where the app user doesn't have BYPASSRLS)
            try:
                cursor.execute("ALTER TABLE postmortems DISABLE ROW LEVEL SECURITY")
                cursor.execute("ALTER TABLE incidents DISABLE ROW LEVEL SECURITY")
                conn.commit()

                cursor.execute("""
                    SELECT DISTINCT COALESCE(p.org_id, i.org_id) as org_id
                    FROM postmortems p
                    JOIN incidents i ON i.id = p.incident_id
                    WHERE p.content IS NOT NULL
                      AND COALESCE(p.org_id, i.org_id) IS NOT NULL
                """)
                pm_orgs = [row[0] for row in cursor.fetchall()]
                conn.commit()

                migrated_count = 0
                for pm_org_id in pm_orgs:
                    cursor.execute("SET myapp.current_org_id = %s", (pm_org_id,))
                    cursor.execute("""
                        INSERT INTO artifacts (org_id, user_id, title, content, category, description,
                                              incident_id, generation_session_id, last_edited_by,
                                              created_at, updated_at)
                        SELECT COALESCE(p.org_id, i.org_id), p.user_id,
                               COALESCE('Postmortem: ' || i.alert_title || ' [' || LEFT(p.incident_id::text, 8) || ']',
                                        'Postmortem (' || p.incident_id || ')'),
                               p.content, 'postmortem',
                               'Generated postmortem for incident: ' || COALESCE(i.alert_title, p.incident_id::text),
                               p.incident_id, p.generation_session_id, 'system',
                               p.generated_at, p.updated_at
                        FROM postmortems p
                        JOIN incidents i ON i.id = p.incident_id
                        WHERE p.content IS NOT NULL
                          AND COALESCE(p.org_id, i.org_id) = %s
                        ON CONFLICT (org_id, category, title) DO NOTHING
                    """, (pm_org_id,))
                    migrated_count += cursor.rowcount
                    conn.commit()

                cursor.execute("RESET myapp.current_org_id")
                # Re-enable RLS (will be re-forced by the RLS setup if it runs again)
                cursor.execute("ALTER TABLE postmortems ENABLE ROW LEVEL SECURITY")
                cursor.execute("ALTER TABLE postmortems FORCE ROW LEVEL SECURITY")
                cursor.execute("ALTER TABLE incidents ENABLE ROW LEVEL SECURITY")
                cursor.execute("ALTER TABLE incidents FORCE ROW LEVEL SECURITY")
                conn.commit()
                if migrated_count > 0:
                    logging.info(f"Migrated {migrated_count} postmortems into artifacts table.")
            except Exception as e:
                logging.warning(f"Error migrating postmortems to artifacts: {e}")
                conn.rollback()

            # Auto-trigger memory migration if old KB tables still have data
            _should_trigger_migration = False
            try:
                cursor.execute("""
                    SELECT EXISTS (
                        SELECT 1 FROM information_schema.tables
                        WHERE table_name = 'knowledge_base_memory'
                    )
                """)
                old_tables_exist = cursor.fetchone()[0]

                if old_tables_exist:
                    cursor.execute("""
                        SELECT EXISTS (
                            SELECT 1 FROM knowledge_base_memory
                            WHERE content IS NOT NULL AND content != ''
                            LIMIT 1
                        )
                        OR EXISTS (
                            SELECT 1 FROM infrastructure_context
                            WHERE content IS NOT NULL AND content != ''
                            LIMIT 1
                        )
                        OR EXISTS (
                            SELECT 1 FROM knowledge_base_documents
                            WHERE status IN ('processed', 'ready')
                              AND storage_path IS NOT NULL
                            LIMIT 1
                        )
                    """)
                    has_source_data = cursor.fetchone()[0]

                    cursor.execute("""
                        SELECT EXISTS (
                            SELECT 1 FROM artifacts
                            WHERE category IN ('context', 'infrastructure', 'runbook')
                            LIMIT 1
                        )
                    """)
                    already_migrated = cursor.fetchone()[0]

                    if has_source_data and not already_migrated:
                        _should_trigger_migration = True
            except Exception as e:
                logging.warning(f"Error checking/triggering memory migration: {e}")
                conn.rollback()

            conn.commit()

            # Rules added to a command policy template after orgs had copied it.
            # Last, so it runs against the final schema and RLS policies.
            try:
                from utils.auth.command_policy import backfill_template_rules
                added_rules = backfill_template_rules(cursor, conn)
                conn.commit()
                if added_rules:
                    logging.info(f"Added {added_rules} template rule(s) to existing org command policies.")
            except Exception as e:
                conn.rollback()
                logging.warning(f"Backfill of template command policy rules: {e}")

            # Enqueue migration AFTER commit so the worker sees the final schema
            if _should_trigger_migration:
                from services.memory.migration_task import migrate_kb_to_memory
                migrate_kb_to_memory.delay()
                logging.info("Triggered automatic KB → memory migration task")

            # Built-in actions added by this release reach existing orgs. Enqueued,
            # not run inline: startup stays fast and one slow org can't block it.
            try:
                from services.actions.scheduler import backfill_system_actions
                backfill_system_actions.delay()
            except Exception:
                logging.exception("Could not enqueue the built-in actions backfill")

            logging.info("Database tables initialized successfully.")
            cursor.close()

        # Outside the init transaction: CREATE INDEX CONCURRENTLY can't run in
        # one, and a plain build would block chat writes on large tables.
        from utils.db.chat_audit_indexes import build_indexes_in_background
        build_indexes_in_background(DB_PARAMS)

    except Exception as e:
        logging.error(f"Error initializing tables: {e}")
        raise


def store_data_in_db(data):
    """
    Stores billing data into PostgreSQL database using connection pool.
    :param data: List of dictionaries with billing data.
    """
    try:
        with db_pool.get_admin_connection() as conn:
            cursor = conn.cursor()  # No RLS needed — cloud_billing_usage not RLS-protected

            insert_query = """
                INSERT INTO cloud_billing_usage (
                    service, sku, category, cost, usage, unit, usage_date,
                    region, project_id, currency, dataset_id, table_name,
                    user_id, provider
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """

            psycopg2.extras.execute_batch(
                cursor,
                insert_query,
                [
                    (
                        row.get("service"),
                        row.get("sku"),
                        row.get("category"),
                        row.get("cost"),
                        row.get("usage"),
                        row.get("unit"),
                        row.get("usage_date"),
                        row.get("region"),
                        row.get("project_id"),
                        row.get("currency"),
                        row.get("dataset_id"),
                        row.get("table_name"),
                        row.get("user_id"),
                        row.get("provider"),
                    )
                    for row in data
                ],
            )

            conn.commit()
            print("Data successfully inserted into the database.")
            cursor.close()

    except DatabaseError as e:
        print(f"Database error during data insertion: {e}")
    except Exception as e:
        print(f"Unexpected error: {e}")


if __name__ == "__main__":
    ensure_database_exists()
    initialize_tables()
