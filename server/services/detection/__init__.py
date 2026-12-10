"""Chat reading ("Dynamic alerting"): Aurora reads public Slack channels for problem reports.

Monitors are ordinary scheduled Actions (services/actions); nothing else lives here.
"""

import os


def chat_intake_enabled() -> bool:
    """Whether Aurora may read chat channels at all on this install.

    DETECTION_CHAT_INTAKE_ENABLED=false is the install's kill switch. On does not
    mean anything is read: each org starts with its Dynamic alerting slider at
    off, and reads nothing until one of its admins moves it
    (services/detection/chat_signals.py).
    """
    return (os.getenv("DETECTION_CHAT_INTAKE_ENABLED") or "true").strip().lower() != "false"
