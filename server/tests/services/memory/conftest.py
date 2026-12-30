import pytest


@pytest.fixture(autouse=True)
def _no_chat_in_context():
    """Start each test outside any chat: the extraction task names its chat in
    the thread's context, as a worker does, and the next test must not inherit it."""
    from utils.cloud import cloud_utils

    def clear():
        cloud_utils._session_id_var.set(None)
        cloud_utils._context.__dict__.pop("session_id", None)

    clear()
    yield
    clear()
