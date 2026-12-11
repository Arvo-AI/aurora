"""Detection memory: checks Aurora writes, runs and retires by itself.

A check is a read-only command plus an assertion about its output, run on a
schedule with no model in the loop. Every check starts ``silent``: its failures
are recorded and reach no one.
"""

import os


# The values of MONITORING_VERSION.
MONITORING_ACTIONS = "actions"
MONITORING_LEGACY = "legacy"
MONITORING_OFF = "off"


def monitoring_version() -> str:
    """Which Monitoring this install runs (MONITORING_VERSION).

    actions, the default: a monitor is a scheduled Action (services/actions).
        The checks and standing questions an install already has keep running
        in the background (checks_run): an upgrade stops nothing. They are on
        no page, nobody can change them and no new one is written.
    legacy: the checks, standing questions and coverage scan in this package.
    off: neither. There is no Monitoring page and nothing runs for one.
    The code and the tables of both versions stay in place whichever is chosen,
    so changing the value loses nothing. Anything else reads as the default.
    """
    value = (os.getenv("MONITORING_VERSION") or "").strip().lower()
    return value if value in (MONITORING_LEGACY, MONITORING_OFF) else MONITORING_ACTIONS


def checks_enabled() -> bool:
    """The switch for the whole legacy feature: MONITORING_VERSION=legacy, and
    DETECTION_CHECKS_ENABLED not false.

    Off means the legacy feature is closed: the agent has no check tools and is
    not told to save checks, nothing new is written, and the legacy page says
    so. Whether what is already saved still runs is checks_run().
    """
    return monitoring_version() == MONITORING_LEGACY and _checks_switch()


def _checks_switch() -> bool:
    return (os.getenv("DETECTION_CHECKS_ENABLED") or "true").strip().lower() != "false"


def checks_run() -> bool:
    """Whether the checks and standing questions already saved are run.

    On legacy, and on actions, where they run in the background so that moving
    to the new Monitoring stops nothing an install had. DETECTION_CHECKS_ENABLED=false
    stops them on either. Never on off.
    """
    return monitoring_version() != MONITORING_OFF and _checks_switch()


def monitoring_enabled() -> bool:
    """Whether this install has a Monitoring page, in either version."""
    return monitoring_version() == MONITORING_ACTIONS or checks_enabled()


def chat_intake_enabled() -> bool:
    """Whether Aurora may read chat channels at all on this install.

    DETECTION_CHAT_INTAKE_ENABLED=false is the install's kill switch, and on
    legacy Monitoring it is off with the feature. On does not mean anything is
    read: each org starts with its Dynamic alerting slider at off, and reads
    nothing until one of its admins moves it (services/detection/chat_signals.py).
    """
    if monitoring_version() == MONITORING_LEGACY and not checks_enabled():
        return False
    return (os.getenv("DETECTION_CHAT_INTAKE_ENABLED") or "true").strip().lower() != "false"


STATE_SILENT = "silent"
STATE_PROVEN = "proven"
STATE_RETIRED = "retired"

STATUS_PASS = "pass"
STATUS_FAIL = "fail"
STATUS_ERROR = "error"
# A run-log entry, not a verdict: a fire drill found the check no longer catches its incident.
STATUS_DRILL_FAILED = "drill_failed"

# Same floor as scheduled actions (services/actions/scheduler.py).
MIN_INTERVAL_SECONDS = 300
DEFAULT_INTERVAL_SECONDS = 900
MAX_INTERVAL_SECONDS = 7 * 24 * 3600

# Where a check came from. Answers "why are you watching this?".
ORIGIN_KINDS = ("incident", "miss", "graph", "explore", "gap", "person")

# A cluster connected by agent or kubeconfig, reached through on_prem_kubectl.
PROVIDER_ONPREM_KUBECTL = "onprem_kubectl"
# A command run on a connected engineer's laptop, reached through laptop_exec.
# It can only run while a laptop is online, and is skipped, not failed, otherwise.
PROVIDER_LAPTOP = "laptop"
# Every other provider value is a cloud_exec provider.
