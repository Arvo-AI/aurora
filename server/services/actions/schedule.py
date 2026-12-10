"""The interval a scheduled Action runs on: one rule for the API and the scheduler."""

MIN_INTERVAL_SECONDS = 300
MAX_INTERVAL_SECONDS = 365 * 24 * 3600  # one year

INTERVAL_ERROR = "on_schedule requires trigger_config.interval_seconds from %d to %d" % (
    MIN_INTERVAL_SECONDS, MAX_INTERVAL_SECONDS)


def usable_interval(value):
    """Whole seconds if the number is an interval a scheduled Action may run on, else None."""
    if not isinstance(value, (int, float)):
        return None
    # A chained comparison is also false for NaN.
    if not MIN_INTERVAL_SECONDS <= value <= MAX_INTERVAL_SECONDS:
        return None
    return int(value)


def stored_interval(text):
    """The same rule for a saved config's value, which the scheduler reads as text.

    A saved value outside the rule counts as "not scheduled", never as an error.
    """
    try:
        return usable_interval(int(text))
    except (TypeError, ValueError):
        return None
